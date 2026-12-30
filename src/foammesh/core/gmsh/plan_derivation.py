"""Configuration state to one immutable, hashed job intent.

Every derived value carries the calculation version that produced it, and
warnings accumulate rather than being dropped, so a job that degraded says so
instead of looking identical to one that did not.
"""

from __future__ import annotations

import copy

from dataclasses import dataclass, field, replace
import hashlib
import json
import math
import re

from foammesh.core.quantities import count_text

from .entity_controls import EntityControls
from .structure import Structure
from .field_catalogue import NativeFields
from .layers import BoundaryLayers, derive_boundary_layers
from .periodic import PeriodicPlan, derive_periodic_pairs
from .point_sizes import PointSizes
from .quality import QualityThresholds, derive_thresholds
from .size_fields import (SizeFieldPlan, derive_size_fields,
                          derive_surface_sizes, field_graph_module,
                          validate_field_graph)
from .sizing import (
    GlobalSizing, SizingError, derive_global_sizing, refuse_section_memory,
)
from .topology import Healing, derive_healing

JOB_SCHEMA_VERSION = 1

#: Gmsh's numeric algorithm codes. Named here once so nothing else carries a
#: magic number, and so the enum parity test can compare both directions.
SURFACE_ALGORITHM = {
    'meshadapt': 1,
    'automatic': 2,
    # Plan 41 GN2 (DP-1388). All nine of Gmsh 4.15.2's 2D algorithms.
    'initial_mesh_only': 3,
    'delaunay': 5,
    'frontal_delaunay': 6,
    'bamg': 7,
    'frontal_delaunay_quads': 8,
    'packing_parallelograms': 9,
    'quasi_structured_quad': 11,
}
#: Plan 31 FC-B. Surface algorithms that write a quadrilateral surface.
#: Plan 41 GN2: this is no longer a gate on the algorithm. The Gmsh route
#: meshes with the algorithm the user chose.
#: DP-7675: nor on the export. The volume meets the quadrilaterals in
#: pyramids, which OpenFOAM reads, and the publisher judges the mesh made.
#:
#: The membership is MEASURED, not read off the option's name, and the
#: measurement removed one of the two the package expected to find here.
#: Counting the elements in the written ``.msh``
#: (``plans/evidence/plan31/fcb-algorithms/surface.json``):
#:
#:   * ``quasi_structured_quad`` (11) wrote 6008 quadrilaterals and 0 triangles
#:     on the duct, 4596 and 0 on the elbow, 8216 and 0 on the sphere, with
#:     recombination off. It always writes quads, so it is gated.
#:   * ``frontal_delaunay_quads`` (8) wrote 0 quadrilaterals on every geometry
#:     with recombination off -- 2240 triangles on the duct, 2612 on the elbow.
#:     It is a triangle algorithm that lays out triangles a later recombination
#:     step can pair up, and it only reaches quads once recombination is on,
#:     which this same gate already refuses. Gating it as well would refuse the
#:     polyMesh route a mesh it can read perfectly well, so it is not here.
QUAD_SURFACE_ALGORITHMS = frozenset({'quasi_structured_quad'})
VOLUME_ALGORITHM = {
    'delaunay': 1,
    # Plan 41 GN2 (DP-1388). All six of Gmsh 4.15.2's 3D algorithms.
    'initial_mesh_only': 3,
    'frontal': 4,
    'rtree': 9,
    'hxt': 10,
    # Plan 31 FC-B. Shipped on the measurement, not on the name: at matched
    # cell count it beat both incumbents on non-orthogonality and skewness on
    # every geometry that meshed, and costs about twice Delaunay's wall clock.
    'mmg3d': 7,
}
#: Volume algorithms that can actually use more than one thread. Gmsh's classic
#: Delaunay and Frontal 3D kernels are sequential implementations: they ignore
#: ``Mesh.MaxNumThreads3D`` entirely. HXT is the parallel tetrahedraliser. So a
#: case asking for sixteen threads with Delaunay selected meshes on one thread
#: and reports no error, which is exactly what a measured sweep of five models
#: showed -- 1.00x speedup at sixteen threads across the board.
THREADED_VOLUME_ALGORITHMS = frozenset({'hxt'})
#: Plan 31 FC-B. MMG3D stays out of this set, and NOT on a measurement: the
#: attempt to make one failed its own positive control. Timing one thread
#: against eight, HXT -- which is in this set because it threads -- came back
#: 1.01x at 7.6k cells and 1.06x at 364k, because the harness times the whole
#: runner and the volume pass is a minority of that. A harness that cannot see
#: the known-parallel kernel thread cannot rule on the one in question. So the
#: entry is withheld on the conservative reading, which understates: a case
#: asking for eight threads is told it got one. See
#: fcb-algorithms/threads.json and threads-large.json.
#: Cell shape -> Mesh.SubdivisionAlgorithm. 0 leaves tetrahedra alone; 2
#: subdivides every cell into hexahedra.
CELL_SHAPE = {
    'tetrahedral': 0,
    # Plan 48 D4 (user, 2026-10-21): the whole Gmsh range, 0-3.
    'quadrangles': 1,
    'hexahedral': 2,
    'barycentric': 3,
}
#: Plan 31 CP-08 item 3. ``Mesh.RecombinationAlgorithm``. MEASURED on
#: duct.step: the four produce four different meshes -- 306 quadrangles and 70
#: leftover triangles, 356 with none left, 460, and 408 -- and 4 read back as
#: 4 and then meshed *nothing*, surface and volume both empty, while 9 was
#: silently clamped to 0. So the four are the whole reachable set.
RECOMBINATION_ALGORITHM = {
    'simple': 0,
    'blossom': 1,
    'simple_full_quad': 2,
    'blossom_full_quad': 3,
    # Plan 48 D4 (user, 2026-10-21): the whole Gmsh range. 4 reads back and
    # logs quads but leaves no 2D element on 4.15.2; the run's element count
    # is what tells the user (fragments/gm2/live-enums.json).
    'bipartite_labelling': 4,
}
#: What each combination is supposed to come out as, checked against what the
#: mesher produced. Surface family first, then volume.
#:
#: MEASURED, and the pyramids are the point: recombination gives a quadrangle
#: *surface* over a pyramid-and-tetrahedron interior, not a hex mesh. A run
#: that promised hexahedra and delivered pyramids would be lying, so the
#: expectation says pyramids.
EXPECTED_FAMILIES = {
    # (cell shape, recombine) -> (surface families, volume families)
    ('tetrahedral', False): (('Triangle',), ('Tetrahedron',)),
    ('tetrahedral', True): (('Quadrilateral',), ('Tetrahedron', 'Pyramid')),
    ('hexahedral', False): (('Quadrilateral',), ('Hexahedron',)),
    # Subdividing a recombined mesh was measured to change nothing: the same
    # 356 quadrangles and 2208 tetrahedra as recombination alone.
    ('hexahedral', True): (('Quadrilateral',), ('Tetrahedron', 'Pyramid')),
    # Plan 48 D4. Subdivision 1 writes an all-quadrangle surface (528 of them
    # on the GM2 probe) and 3 splits each tetrahedron into four.
    ('quadrangles', False): (('Quadrilateral',), ('Tetrahedron', 'Pyramid')),
    ('quadrangles', True): (('Quadrilateral',), ('Tetrahedron', 'Pyramid')),
    ('barycentric', False): (('Triangle',), ('Tetrahedron',)),
    ('barycentric', True): (('Quadrilateral',), ('Tetrahedron', 'Pyramid')),
}
#: Plan 31 FC-C. What automatic structuring owes at the whole-mesh grain,
#: which is nothing -- and saying nothing here is the honest answer rather
#: than a weakened one.
#:
#: The family list is an *and*: every name in it must appear in the finished
#: mesh or the run warns. That works for a request whose answer is one family
#: for the whole model, and automatic structuring is not such a request.
#: MEASURED on Gmsh 4.15.2: a unit box came back as 150 quadrilaterals over
#: 125 hexahedra, with no triangle and no tetrahedron in it; the same request
#: on a box beside a sphere came back as 132 triangles and 150 quadrilaterals
#: over 207 tetrahedra and 125 hexahedra. Both are correct outcomes of the
#: same request. Naming all four families would make the first mesh warn for
#: the triangles it was right not to have; naming the hexahedral pair would
#: make the second warn for a sphere no interpolation could have structured.
#:
#: So the run makes no whole-mesh promise and makes a per-volume one instead:
#: the runner's ``measure_structuring`` counts every volume separately and
#: reports which ones came back with no tetrahedra in them. That is a
#: stricter reading than a family census, not a looser one -- it can tell a
#: model that went half structured from one that went fully structured, which
#: no whole-mesh list can.
AUTOMATIC_STRUCTURING_FAMILIES: tuple = ((), ())
QUALITY_MEASURE = {'sicn': 0, 'sige': 1, 'gamma': 2, 'disto': 3}
CURVE_LAW = {'progression': 'Progression', 'bump': 'Bump', 'beta': 'Beta'}
#: DP-6164. ``setTransfiniteSurface``'s arrangement words.
SURFACE_ARRANGEMENT = {'left': 'Left', 'right': 'Right',
                       'alternateleft': 'AlternateLeft',
                       'alternateright': 'AlternateRight'}
EXPORT_VERSION = 'gmsh.export.v1'
#: ``Mesh.Format`` for Gmsh's own SU2 writer. Named once so the runner and the
#: derivation cannot disagree about which code means what.
SU2_FORMAT_CODE = 42
#: ``Mesh.Format`` for "decide from the file extension", which is what every
#: route but a forced SU2 write wants.
AUTO_FORMAT_CODE = 10

#: What the Gmsh mesher itself produces and this application can read back.
#: Plan 31 CP-01 (C31-01/C31-02). Element order used to be a property of the
#: target solver alone -- one table, ``SOLVER_ELEMENT_ORDERS`` -- so an
#: *export* adapter decided whether Gmsh was allowed to mesh at all. That was
#: backwards in both directions: quadratic meshing was reachable only by naming
#: SU2 as the target, and it stopped being reachable the moment that optional
#: exporter was found unqualified (C31-02). There are two capabilities here and
#: they are now two tables: what Gmsh can mesh, and what each export adapter
#: can represent. MEASURED: ``core/mesh/census.py`` MSH_VOLUME_TYPES reads
#: types 11/12/13/14/17/18/19, so a second-order MSH is a mesh this application
#: counts, summarises and keeps; exporting it is a separate question from
#: meshing it.
#: DP-3006 (user decision D4): the mesher takes Gmsh's own range, 1-10. The
#: OpenFOAM and SU2 limits are not enforced here; they come from the target
#: matrix at Export (GM4).
#: DP-2699. Order 3 is here because the Generate page's Set order reaches 3
#: (``generate_actions._set_order`` bounds it 1-3) and the census reads the
#: cubic MSH codes (``MSH_HIGHER_ORDER_VOLUME_TYPES``: 29, 92, ...). With the
#: table at (1, 2) the stored batch field could not hold the order the page
#: had just meshed at, so a saved project lost it.
MESHER_ELEMENT_ORDERS: tuple[int, ...] = tuple(range(1, 11))

#: What each *export adapter* can represent. A target token absent from this
#: table names no exporter, so the mesher's own capability applies and the run
#: is native-only.
EXPORTER_ELEMENT_ORDERS: dict[str, tuple[int, ...]] = {
    'openfoam': (1,),
    'su2': (1,),
}
#: Per export adapter, why an order it declines is declined. Written to be
#: shown to a user unchanged.
#:
#: Plan 41 GN2 (DP-1396). These are reasons an EXPORT gives. They used to be
#: the reason the mesher was held to order 1; the mesh is now made at the
#: order the user chose and only the export that cannot take it declines.
#: DP-8112. They stand in the notes of a run from before it meshes, and of one
#: that is refused, so none of them says that a mesh was made.
ELEMENT_ORDER_REFUSALS: dict[tuple[str, int], str] = {
    ('openfoam', 2): (
        'OpenFOAM 13 reads first-order MSH 2.2 and nothing else — gmshToFoam '
        'and the direct polyMesh publisher both do — so no polyMesh is '
        'published from a quadratic mesh. The native MSH of an order-2 mesh '
        'is kept and counted.'),
    ('su2', 2): (
        "FoamMesh's own SU2 reader and census hold the linear VTK type codes "
        'only — 10, 12, 13 and 14 — so a quadratic SU2 file, whose cells '
        'carry code 24, is one this application would write and then be unable '
        'either to open or to count. So no SU2 file is written; the native '
        'MSH of an order-2 mesh is kept and counted.'),
    # DP-2699. Order 3 is a mesher order now, so each export says why it
    # declines it too (``export_refusals`` indexes this table by the order).
    ('openfoam', 3): (
        'OpenFOAM 13 reads first-order MSH 2.2 and nothing else — gmshToFoam '
        'and the direct polyMesh publisher both do — so no polyMesh is '
        'published from a cubic mesh. The native MSH of a mesh of order 3 '
        'is kept and counted.'),
    ('su2', 3): (
        "FoamMesh's own SU2 reader and census hold the linear VTK type codes "
        'only — 10, 12, 13 and 14 — so a cubic SU2 file is one this '
        'application would write and then be unable either to open or to '
        'count. So no SU2 file is written; the native MSH of a mesh of '
        'order 3 is kept and counted.'),
}
#: The order every route accepts, and therefore what an unknown target clamps
#: to.
DEFAULT_ELEMENT_ORDER = 1


def _schema_default(*path, fallback=None):
    """The shipped default for one schema leaf.

    Plan 29 WP8. A default restated in a second place is a default that drifts:
    the thread count shipped as 1 in the schema and 4 here, so a project that
    had never touched the control derived a different job from the one the page
    showed.
    """
    from foammesh.db.configurations_schema import schema as CONFIGURATIONS_SCHEMA

    node = CONFIGURATIONS_SCHEMA
    for key in path:
        try:
            node = node[key]
        except (KeyError, TypeError):
            return fallback
    value = getattr(node, 'default', None)
    try:
        return value() if callable(value) else fallback
    except Exception:
        return fallback


#: The MSH versions this application's own readers parse. Plan 31 CP-01
#: (C31-01). MEASURED by grepping every consumer of the native MSH:
#: ``core/gmsh/publish.py`` ``read_msh`` refuses a header that does not start
#: "2." outright, and ``core/quality/geometry_fidelity/boundary.py`` calls the
#: same ``read_msh``. Nothing in the product turns 4.1 into a polyMesh.
#:
#: This tuple is about *publication*, not about reading. Plan 31 DP-17 taught
#: ``core/mesh/census.py`` ``msh_element_census`` both block grammars, because
#: as a 2.2 parser it did not refuse 4.1 -- it read the ``$Nodes`` header's
#: field 0, the entity-block count, as the node count, and invented a mesh.
#: Counting a file is not publishing it, so this stays at 2.2.
READABLE_MSH_VERSIONS: tuple[float, ...] = (2.2,)
#: The version every Gmsh run writes.
#:
#: Plan 30 WP12 made this a function of the target solver -- 4.1 for SU2, 2.2
#: otherwise -- on the reasoning that only 4.1 carries mid-side nodes. Two
#: things were wrong with that. The version travelled with the *target* while
#: :attr:`ExportSettings.publishes_poly_mesh` travelled with the *order*, so a
#: first-order SU2 run wrote 4.1 and was then handed to the polyMesh publisher,
#: which reads 2.2 only: C31-01, a route that could not complete. And the
#: premise does not hold -- MSH 2.2 carries second-order elements as types
#: 11/12/13/14/17/18/19, which is exactly the table ``core/mesh/census.py``
#: already reads out of 2.2 files. One version, the one every reader here
#: accepts, removes the disagreement rather than relabelling it.
NATIVE_MSH_VERSION = 2.2
DEFAULT_MSH_VERSION = NATIVE_MSH_VERSION

#: Targets whose export is a ``constant/polyMesh``. Plan 31 CP-01. SU2 is not
#: one of them: it reads the file Gmsh wrote, and publishing a polyMesh for it
#: made an optional file export depend on the OpenFOAM publisher and, through
#: the QA task, on a checkMesh binary that route never needs. ``unselected``
#: stays here because a run with no target still owes the user a mesh the
#: viewport and checkMesh can open; nothing about it is SU2-specific.
POLY_MESH_TARGETS = frozenset({'openfoam', 'unselected'})


class PlanDerivationError(ValueError):
    pass


#: The files a Gmsh run may be asked to write *beside* its native MSH, and what
#: a cold read-back measured each one still carrying.
#:
#: Plan 31 FC-A, ledger row ``export-formats-unexposed``. MEASURED 2026-09-06
#: with Gmsh 4.15.2 in the ``OpenFOAM13Runtime`` distro -- script and output at
#: ``plans/evidence/plan31/fca-format-io/formats.json`` -- on one box meshed to
#: 307 nodes, 984 tetrahedra and 204 named boundary triangles, carrying three
#: named faces and one named volume:
#:
#: ``med``   80309 bytes, and the reopened file returns 307 nodes, 984 tets and
#:           all four group names -- but padded with spaces to 80 characters,
#:           so a reader comparing names has to strip them first.
#: ``cgns``  62905 bytes, 307 nodes, 984 tets, all four group names exactly.
#:
#: ``vtk`` is writable and deliberately absent: it read back with the right
#: element counts and **no physical groups at all**, so it cannot carry the
#: patch identity this product publishes by, and a file whose identity cannot
#: be checked is not a mesh export here.
COMPANION_EXPORT_FORMATS: dict[str, dict] = {
    'med': {
        'suffix': '.med',
        'carries_group_names': True,
        'note': 'group names round-trip, padded to 80 characters',
    },
    'cgns': {
        'suffix': '.cgns',
        'carries_group_names': True,
        'note': 'group names round-trip exactly',
    },
}

#: The formats a run writes that are not companions: the native mesh every
#: reader here parses, and the SU2 file the SU2 route hands to the solver.
NATIVE_EXPORT_FORMATS = ('msh', 'su2')


def companion_export_formats(requested) -> tuple[str, ...]:
    """The companion tokens in *requested*, refusing any that is not measured.

    A companion is an addition and never a replacement. The MSH is what the
    polyMesh publisher, the element census and the geometry-fidelity check all
    read, so a run asked for a MED alone would finish having written nothing
    this application can open; :func:`execution.write_job` therefore always
    asks for the MSH too, and this names only the extras.

    Refusing an unmeasured token is the point of the function. Gmsh writes 39
    extensions in this build and can re-read 28 of them, and the difference
    matters here: a format the product cannot read back is a file whose
    identity it can never check.
    """
    from .export_writers import retired
    for token in requested:
        if retired(token):
            # DP-1437: a project or job naming the retired Medit writer.
            raise PlanDerivationError(retired(token))
    unknown = sorted({str(token) for token in requested}
                     - set(COMPANION_EXPORT_FORMATS)
                     - set(NATIVE_EXPORT_FORMATS))
    if unknown:
        raise PlanDerivationError(
            'no measured Gmsh writer for: ' + ', '.join(unknown)
            + '. The measured companion formats are '
            + ', '.join(sorted(COMPANION_EXPORT_FORMATS)) + '.')
    return tuple(token for token in requested
                 if str(token) in COMPANION_EXPORT_FORMATS)


def solver_token(target_solver) -> str:
    """``TargetSolver``, enum member or string -> the token this module uses."""
    return str(getattr(target_solver, 'value', target_solver)
               or 'unselected').split('.')[-1].lower()


def supported_element_orders(target_solver=None) -> tuple[int, ...]:
    """The element orders the MESHER may be asked for.

    Plan 41 GN2 (G2). This used to be the intersection of what Gmsh can mesh
    and what the selected export adapter can represent, so choosing OpenFOAM
    took order 2 away from the mesher. The target no longer enters: the answer
    is Gmsh's, and an export that cannot take the result declines it at the
    export (:func:`export_refusals`). The argument is kept so a caller that
    still passes one does not break; it is ignored.
    """
    return MESHER_ELEMENT_ORDERS


def exporter_element_orders(target_solver) -> tuple[int, ...]:
    """The orders the export adapter of *target_solver* can represent."""
    token = solver_token(target_solver)
    return EXPORTER_ELEMENT_ORDERS.get(
        'openfoam' if token in POLY_MESH_TARGETS else token,
        MESHER_ELEMENT_ORDERS)


def element_order_options(target_solver=None
                          ) -> tuple[tuple[int, bool, str], ...]:
    """``(order, supported, note)`` for every order Gmsh can mesh.

    Every order is supported -- the target does not grey a mesher control. The
    note is what the export of the selected target will say about that order,
    so a page can show it beside the control instead of removing the control.
    """
    token = solver_token(target_solver)
    return tuple(
        (order, True,
         export_refusals(token, order)[0] if export_refusals(token, order)
         else '')
        for order in MESHER_ELEMENT_ORDERS)


def _order_refusal(exporter: str, order: int) -> str:
    """The reason *exporter* declines *order*; orders above 3 share one text."""
    reason = ELEMENT_ORDER_REFUSALS.get((exporter, order))
    if reason:
        return reason
    name = 'OpenFOAM 13' if exporter == 'openfoam' else 'SU2'
    return (f'{name} takes first-order elements only, so nothing is written '
            f'for it from an order-{order} mesh. The native MSH of such a '
            'mesh is kept and counted.')


def export_refusals(target_solver, order: int,
                    ) -> tuple[str, ...]:
    """Why the export of *target_solver* declines a mesh, in plain words.

    Plan 41 G2: a refusal belongs to the export that cannot take the mesh,
    never to the mesher upstream of it. Empty when the export takes it.
    """
    token = solver_token(target_solver)
    reasons: list[str] = []
    if token in POLY_MESH_TARGETS:
        # A run with no target chosen names no OpenFOAM export, so it is not
        # told about OpenFOAM's reader; it publishes no polyMesh from a
        # quadratic mesh, as it never did.
        if token == 'openfoam' and order not in EXPORTER_ELEMENT_ORDERS[
                'openfoam']:
            reasons.append(_order_refusal('openfoam', order))
    elif token == 'su2':
        if order not in EXPORTER_ELEMENT_ORDERS['su2']:
            reasons.append(_order_refusal('su2', order))
    return tuple(reasons)


@dataclass(frozen=True)
class Algorithms:
    surface: str
    volume: str
    cell_shape: str
    #: Plan 30 WP12. Whether the surfaces are recombined into quads before the
    #: 3D pass, whatever the target.
    recombine: bool = False
    #: Plan 31 CP-08 item 3. Which recombiner, by name. Only consulted when
    #: :attr:`recombine` is set.
    recombination_algorithm: str = 'blossom'
    #: Plan 31 FC-B. Whether a surface that defeats the chosen algorithm may be
    #: retried with another one (``Mesh.AlgorithmSwitchOnFailure`` and
    #: ``Mesh.MaxRetries``). Gmsh's own default is on; what this adds is that
    #: the run says which algorithm each surface was finally meshed with.
    fallback: bool = True
    #: Plan 48 D4 (DP-2952). ``Mesh.MaxRetries``, its own number now: how
    #: many times Gmsh retries a curve or surface left with a pending mesh.
    #: Gmsh's default (10); it used to be 10 or 0 from :attr:`fallback`.
    max_retries: int = 10
    #: Plan 31 FC-C. Whether the recombined surfaces are split back into
    #: triangles before the volume pass. Only consulted when
    #: :attr:`recombine` is set, and the reason it exists is the route that
    #: cannot read quadrangles: instead of clearing the recombination and
    #: meshing as though it had never been asked for, the run recombines and
    #: splits, and the target gets tetrahedra out of a surface mesh the
    #: recombiner shaped.
    split_quadrangles: bool = False
    #: Plan 31 FC-C. Whether the run also asked Gmsh to structure whatever it
    #: could by itself. Carried here only because it changes the families the
    #: run owes; the control itself lives under ``gmsh/structuring``.
    automatic_structuring: bool = False
    warnings: tuple = ()

    @property
    def surface_code(self) -> int:
        return SURFACE_ALGORITHM[self.surface]

    @property
    def volume_code(self) -> int:
        return VOLUME_ALGORITHM[self.volume]

    @property
    def subdivision_code(self) -> int:
        return CELL_SHAPE[self.cell_shape]

    def section_shape(self) -> tuple:
        """What the count of the cells of a flat section goes by."""
        return (self.recombine, self.split_quadrangles,
                CELL_SHAPE.get(self.cell_shape, 0))

    @property
    def recombination_code(self) -> int:
        return RECOMBINATION_ALGORITHM[self.recombination_algorithm]

    #: Plan 31 FC-B. Whether the *surface algorithm alone* writes quads.
    #: MEASURED: ``Mesh.Algorithm`` 11 writes quadrilaterals with
    #: ``Mesh.RecombineAll`` off; 8 writes triangles until something
    #: recombines them, which is exactly what "Frontal-Delaunay for quads"
    #: means -- a triangulation laid out to recombine well.
    @property
    def surface_writes_quads(self) -> bool:
        return self.surface == 'quasi_structured_quad'

    @property
    def expected_families(self) -> tuple:
        """``(surface families, volume families)`` this combination owes."""
        if self.automatic_structuring:
            return AUTOMATIC_STRUCTURING_FAMILIES
        # A split mesh owes what an unrecombined one owes: the quadrangles are
        # gone by the time the volume pass runs, so no pyramid can be made
        # against one. MEASURED, and the pyramids are how it is checked.
        recombined = bool(self.recombine) and not self.split_quadrangles
        surface, volume = EXPECTED_FAMILIES[(self.cell_shape, recombined)]
        if self.surface_writes_quads and not self.recombine:
            # The quad surfacer is closed onto the tetrahedral interior the
            # same way recombination is, so the volume owes pyramids too.
            # Guarded on `recombine` rather than on `recombined`: the runner
            # splits only when recombination is on, so a split run splits this
            # surfacer's quadrangles too, and the families EXPECTED_FAMILIES
            # already gave are the right ones.
            surface = ('Quadrilateral',)
            if self.cell_shape == 'tetrahedral':
                volume = ('Tetrahedron', 'Pyramid')
        return surface, volume

    def to_dict(self) -> dict:
        data = self._to_dict()
        # Plan 48 DP-2952: the number travels only when it is not what the
        # fallback box gave (10 on, 0 off), so an untouched project writes
        # the same job, byte for byte, as before the field.
        if self.max_retries == (10 if self.fallback else 0):
            del data['maxRetries']
        return data

    def _to_dict(self) -> dict:
        return {
            'surface': self.surface, 'surfaceCode': self.surface_code,
            'volume': self.volume, 'volumeCode': self.volume_code,
            'cellShape': self.cell_shape,
            'subdivisionAlgorithm': self.subdivision_code,
            'recombine': self.recombine,
            'recombinationAlgorithm': self.recombination_algorithm,
            'recombinationCode': self.recombination_code,
            'fallback': self.fallback,
            'maxRetries': self.max_retries,
            'splitQuadrangles': self.split_quadrangles,
            # Carried into the job so the runner can hold the mesh it produced
            # against the mesh this combination was supposed to produce. The
            # runner cannot work it out for itself: by the time it counts
            # elements the cell shape is a bare option code.
            'expectedSurfaceFamilies': list(self.expected_families[0]),
            'expectedVolumeFamilies': list(self.expected_families[1]),
        }


@dataclass(frozen=True)
class Structuring:
    """Structure the model asks for as a whole, rather than face by face.

    Plan 31 FC-C. ``mesh.setTransfiniteAutomatic`` is the only control here so
    far: it walks the model and structures every volume it can. The result is
    per volume, so nothing in this class claims the mesh came back structured
    -- that is counted out of the mesh by the runner.
    """

    automatic: bool = False
    #: Plan 31 FC-C. Structure the inside of a three-sided transfinite face
    #: as well as its boundary. MEASURED: 120 triangles became 64 -- 8x8 --
    #: on a triangle carrying nine nodes a side.
    transfinite_tri: bool = False
    warnings: tuple = ()

    def to_dict(self) -> dict:
        return {'automatic': self.automatic,
                'transfiniteTri': self.transfinite_tri}


@dataclass(frozen=True)
class Farfield:
    """An external-flow domain built by the runner, not supplied as a file.

    Plan 30 WP12. Section 4.1 recorded "Booleans, farfield box generation: N
    -- assembly fixtures ship a ``_farfield.stl`` because the app cannot make
    one". The box is described here as a multiple of the geometry's own size,
    and built by the runner, which is the only place that knows the imported
    bounding box.
    """

    enabled: bool = False
    #: Multiples of the bounding-box diagonal, added on every side.
    padding: float = 2.0
    #: Plan 31 CP-08 item 7. What the cut should do with a pocket it leaves
    #: inside the geometry: ``discard``, ``keep`` or ``refuse``.
    sealed_cavities: str = 'discard'
    #: Plan 37 UF13. The rest of the shared farfield specification
    #: (``core/mesh/farfield_spec.py``): the primitive's shape and where it
    #: sits. Lengths in metres; the axis is a direction.
    shape: str = 'box'
    centre_mode: str = 'auto'
    centre: tuple = (0.0, 0.0, 0.0)
    radius: float = 1.0
    length: float = 2.0
    axis: tuple = (1.0, 0.0, 0.0)
    #: DP-9111. The sides of the box one by one, as the specification has them.
    each_side: bool = False
    sides: tuple = ()
    #: DP-7715. How cells grow from the bodies to this domain
    #: (``core/gmsh/domain_growth``); empty while one size is kept.
    growth: dict = field(default_factory=dict)

    def spec(self):
        from foammesh.core.mesh.farfield_spec import FarfieldSpec

        return FarfieldSpec(
            enabled=self.enabled, shape=self.shape,
            centre_mode=self.centre_mode, centre=tuple(self.centre),
            padding=self.padding, radius=self.radius, length=self.length,
            axis=tuple(self.axis), sealed_cavities=self.sealed_cavities,
            each_side=self.each_side, sides=tuple(self.sides))

    def to_dict(self) -> dict:
        # Plan 37 UF13. The padded box writes exactly the three keys it
        # always wrote, so the job digest of a pre-UF13 project -- and so
        # its cached mesh -- does not change because the store grew.
        return self.spec().job_dict()


@dataclass(frozen=True)
class Dimensionality:
    """Whether this job meshes a volume, a planar section, or a wedge of one.

    FC-E. The dimension travels on the job because three separate things read
    it and none of them can infer it: the runner picks ``generate(2)`` or
    ``generate(3)``, the import check decides whether a model with no volumes
    is a failed CAD import or exactly what was asked for, and the publisher
    decides whether a surface-only mesh becomes one cell of thickness or a
    refusal. Inferring it from the mesh is what made the old refusal wrong --
    it named a cause ("the CAD imported without solids") for a fact it had
    measured ("no volume cells").
    """

    mode: str = 'three_d'
    thickness: float = 0.01
    wedge_angle: float = 5.0
    wedge_axis: str = 'x'
    front_patch: str = 'front'
    back_patch: str = 'back'
    warnings: tuple[str, ...] = ()
    #: DP-675. ``((name, (curve tag, ...)), ...)``: the patch each boundary
    #: curve of a section is published as. A curve not listed keeps
    #: ``edge_<tag>``.
    edge_names: tuple = ()

    @property
    def planar(self) -> bool:
        """Whether Gmsh should mesh a surface rather than a volume."""
        return self.mode in ('two_d', 'axisymmetric')

    @property
    def generate_dimension(self) -> int:
        return 2 if self.planar else 3

    def to_dict(self) -> dict:
        return {
            'mode': self.mode, 'planar': self.planar,
            'generateDimension': self.generate_dimension,
            'thickness': self.thickness, 'wedgeAngle': self.wedge_angle,
            'wedgeAxis': self.wedge_axis, 'frontPatch': self.front_patch,
            'backPatch': self.back_patch, 'warnings': list(self.warnings),
            'edgeNames': {name: list(tags) for name, tags in self.edge_names},
            'calculation_version': DIMENSION_VERSION,
        }


#: Every ``mode`` this derivation accepts, and what it means for the runner.
MESH_DIMENSIONS = ('three_d', 'two_d', 'axisymmetric')
DIMENSION_VERSION = 'gmsh.dimensionality.v1'
#: Above this the wedge transform stops being a small-angle one, and the two
#: faces are far enough apart that the cells against the axis are visibly
#: curved. OpenFOAM does not refuse a larger angle; this derivation says so
#: rather than letting the run look ordinary.
WEDGE_ANGLE_ADVISED_MAX = 5.0


def _number(value, default: float) -> float:
    """A typed number, or the default when nothing was typed at all."""
    if value is None or value == '':
        return default
    return float(value)


#: A patch name OpenFOAM and SU2 both take: a word, no spaces or punctuation.
_PATCH_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')


def parse_edge_names(text) -> tuple:
    """``'inlet: 1; walls: 2, 4'`` -> ``(('inlet', (1,)), ('walls', (2, 4)))``.

    DP-675 (field audit 0924 gmsh-generate-export D11). A section's boundary
    is curves, and the prepared-geometry store names faces, so there is no
    name to inherit: the user names the curves by the tag a first run
    publishes as ``edge_<tag>``. Refused with the offending entry named, never
    guessed.
    """
    names: list = []
    seen: dict = {}
    for entry in str(text or '').replace(chr(10), ';').split(';'):
        entry = entry.strip()
        if not entry:
            continue
        name, colon, tags = entry.partition(':')
        name = name.strip()
        if not colon or not _PATCH_NAME.match(name):
            raise PlanDerivationError(
                f'edge names: {entry!r} is not "name: tag, tag"; a name is '
                'one word of letters, digits and underscores, followed by a '
                'colon and the curve tags a first run named edge_<tag>')
        numbers = []
        for token in re.split(r'[\s,]+', tags.strip()):
            if not token:
                continue
            token = token[5:] if token.lower().startswith('edge_') else token
            if not token.isdigit() or int(token) <= 0:
                raise PlanDerivationError(
                    f'edge names: {token!r} in {entry!r} is not a curve tag; '
                    'tags are the positive numbers in edge_<tag>')
            tag = int(token)
            if tag in seen and seen[tag] != name:
                raise PlanDerivationError(
                    f'edge names: curve {tag} is named both {seen[tag]!r} '
                    f'and {name!r}; a curve belongs to one patch')
            seen[tag] = name
            numbers.append(tag)
        if not numbers:
            raise PlanDerivationError(
                f'edge names: {name!r} lists no curve tags')
        names.append((name, tuple(numbers)))
    merged: dict = {}
    for name, tags in names:
        merged.setdefault(name, [])
        merged[name].extend(tag for tag in tags if tag not in merged[name])
    return tuple((name, tuple(tags)) for name, tags in merged.items())


def derive_dimensionality(values: dict) -> Dimensionality:
    values = dict(values or {})
    mode = _enum(values.get('mode'), 'three_d')
    warnings: list[str] = []
    if mode not in MESH_DIMENSIONS:
        raise PlanDerivationError(
            f'{mode!r} is not a meshing dimensionality; this product meshes '
            + ', '.join(MESH_DIMENSIONS))
    # `or default` would be wrong here: it turns a typed zero into the
    # default, so a user who asked for a zero-thickness mesh or a zero-degree
    # wedge would get 0.01 m and 5 degrees with nothing said. Only an absent
    # or empty value defaults.
    thickness = _number(values.get('thickness'), 0.01)
    if thickness <= 0:
        raise PlanDerivationError(
            'the front-to-back thickness of a planar mesh has to be positive; '
            f'{thickness!r} would put both empty patches on the same plane')
    angle = _number(values.get('wedgeAngle'), 5.0)
    if mode == 'axisymmetric':
        if not 0 < angle <= 10.0:
            raise PlanDerivationError(
                f'a wedge angle of {angle:g} degrees is outside the range this '
                'product meshes (0 to 10); OpenFOAM applies a small-angle '
                'transform across a wedge pair')
        if angle > WEDGE_ANGLE_ADVISED_MAX:
            warnings.append(
                f'the wedge angle is {angle:g} degrees; OpenFOAM treats a '
                'wedge as a small-angle sector and its own cases use '
                f'{WEDGE_ANGLE_ADVISED_MAX:g}')
    axis = _enum(values.get('wedgeAxis'), 'x')
    if axis not in ('x', 'y', 'z'):
        raise PlanDerivationError(
            f'{axis!r} is not a coordinate axis; a wedge is revolved about '
            'x, y or z')
    front = str(values.get('frontPatch') or 'front')
    back = str(values.get('backPatch') or 'back')
    if front == back:
        raise PlanDerivationError(
            f'the front and back patches are both named {front!r}; the two '
            'faces of a planar mesh have to be two patches')
    edge_names = parse_edge_names(values.get('edgeNames'))
    for name, _tags in edge_names:
        if name in (front, back):
            raise PlanDerivationError(
                f'edge names: {name!r} is also the name of the front or back '
                'face; a boundary curve and a face cannot share a patch')
    from foammesh.core.export.poly_mesh_writer import one_word

    same = one_word((front, back, *(name for name, _tags in edge_names)))
    if same:                                                 # DP-8872
        raise PlanDerivationError(
            f'the patches {same[0]!r} and {same[1]!r} would both be called '
            f'{same[2]} in the mesh; give one of them another name')
    return Dimensionality(
        mode=mode, thickness=thickness, wedge_angle=angle, wedge_axis=axis,
        front_patch=front, back_patch=back, warnings=tuple(warnings),
        edge_names=edge_names)


@dataclass(frozen=True)
class Parallel:
    threads: int
    #: Whether the chosen volume algorithm can use those threads. False means
    #: the 3D pass runs on one thread regardless; surface meshing still threads,
    #: because independent faces are meshed concurrently whatever the 3D kernel.
    volume_threaded: bool = True
    #: Plan 48 ST (DP-4605). Gmsh 4.15.2 with more than one thread meshes the
    #: same model into different element counts from run to run (2047 against
    #: 2068 tetrahedra on one model). True runs 1D, 2D and 3D on one thread.
    reproducible: bool = False
    #: Plan 48 D4 (DP-2952). Threads for curves, surfaces and volumes
    #: (``Mesh.MaxNumThreads1D/2D/3D``). 0 is automatic: as many as
    #: :attr:`threads`, which is what every stage ran on before these
    #: existed. A job carries a stage only when it is set, so an untouched
    #: project writes the job it always wrote.
    curve_threads: int = 0
    surface_threads: int = 0
    volume_threads: int = 0

    @property
    def requested_volume_threads(self) -> int:
        return self.volume_threads or self.threads

    @property
    def effective_volume_threads(self) -> int:
        return self.requested_volume_threads if self.volume_threaded else 1

    def to_dict(self) -> dict:
        out = {'threads': self.threads,
               'volumeThreaded': self.volume_threaded,
               'effectiveVolumeThreads': self.effective_volume_threads}
        for key, value in (('curveThreads', self.curve_threads),
                           ('surfaceThreads', self.surface_threads),
                           ('volumeThreads', self.volume_threads)):
            if value:
                out[key] = value
        if self.reproducible:
            out['reproducible'] = True
        return out


@dataclass(frozen=True)
class ExportSettings:
    """What Gmsh writes, and at what element order.

    Plan 29 WP8, corrected by Plan 30 WP-07, corrected again by Plan 31 CP-01.
    Order is a mesher capability constrained by whichever export adapter was
    selected: :data:`MESHER_ELEMENT_ORDERS` says what Gmsh can produce and this
    application can read back, :data:`EXPORTER_ELEMENT_ORDERS` says what each
    export can represent, and the derivation clamps to the intersection and
    says why in :attr:`warnings`.

    The three answers this class gives -- the file version, the format, and
    whether a polyMesh is published -- have to describe one run. They did not:
    :attr:`msh_version` read the target and :attr:`publishes_poly_mesh` read
    the order, so an order-1 SU2 case wrote MSH 4.1 and was then sent to a
    publisher that parses 2.2 only (C31-01). :meth:`__post_init__` now refuses
    to construct a settings object whose file no invoked reader could open.
    """

    target_solver: str
    element_order: int
    second_order_incomplete: bool
    mesh_format: str
    #: Plan 31 FC-D. Straight midside nodes rather than nodes projected onto
    #: the CAD. Optional with a False default because that is Gmsh's own, and
    #: because every stored case predates the control.
    second_order_linear: bool = False
    #: Plan 31 FC-D. Whether the nodes are renumbered before the file is
    #: written. Independent of the order: it is about the numbering, not the
    #: shapes, so every route may ask for it.
    renumber: bool = False
    #: DP-1471. The Gmsh name of the renumbering method (RCMK, Hilbert or
    #: Metis); read only when `renumber` is on.
    renumber_method: str = 'RCMK'
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Refuse a combination whose file and reader disagree.

        The C31-01 invariant, enforced where the combination is made rather
        than discovered at publication time by a reader complaining that the
        mesh "declares 4.1 version". There is no route that should be able to
        produce such a settings object; if one appears, it is a bug in this
        module and it fails here with the numbers in the message.
        """
        if (self.publishes_poly_mesh
                and self.msh_version not in READABLE_MSH_VERSIONS):
            raise PlanDerivationError(
                f'the {self.target_solver} route would publish a polyMesh from '
                f'an MSH {self.msh_version:g} file, and the publisher reads '
                + ' or '.join(f'{item:g}' for item in READABLE_MSH_VERSIONS)
                + ' only')

    @property
    def msh_version(self) -> float:
        """``Mesh.MshFileVersion`` for this run.

        Plan 31 CP-01. One version, :data:`NATIVE_MSH_VERSION`, because it is
        the only one anything in this application reads: the polyMesh
        publisher, the element census and the geometry-fidelity check all parse
        MSH 2.2. Second order survives it -- 2.2 carries element types 11
        through 19 -- so nothing is lost by not writing 4.1, and what was lost
        by writing it was every reader.
        """
        return NATIVE_MSH_VERSION

    @property
    def format_code(self) -> int:
        """``Mesh.Format`` for this route.

        Gmsh picks a writer from the file extension unless told otherwise, so
        only the forced SU2 write names a code.
        """
        return (SU2_FORMAT_CODE if self.mesh_format == 'su2'
                else AUTO_FORMAT_CODE)

    @property
    def writes_su2(self) -> bool:
        """Whether this run produces ``mesh.su2`` beside the ``.msh``."""
        return self.mesh_format == 'su2'

    @property
    def publishes_poly_mesh(self) -> bool:
        """Whether this run's ``.msh`` becomes ``constant/polyMesh``.

        Two conditions, both of them about the *export*, not the mesh. The
        target has to be one whose export is a polyMesh at all
        (:data:`POLY_MESH_TARGETS`) -- an SU2 case reads the file Gmsh wrote,
        and publishing one for it dragged the OpenFOAM publisher and the
        checkMesh binary into a route that needs neither. And the mesh has to
        be linear, because polyMesh is a linear format and the publisher reads
        the four linear MSH volume types.

        Answering both here rather than at the publisher is the point: the
        publisher's refusal reads "the mesh has no volume cells", which
        describes a failed import and not a quadratic mesh.
        """
        return (self.target_solver in POLY_MESH_TARGETS
                and self.element_order == 1)

    def to_dict(self) -> dict:
        return {
            'targetSolver': self.target_solver,
            'elementOrder': self.element_order,
            'secondOrderIncomplete': self.second_order_incomplete,
            'secondOrderLinear': self.second_order_linear,
            'renumber': self.renumber,
            'meshFormat': self.mesh_format,
            'mshVersion': self.msh_version,
            'formatCode': self.format_code,
            'writesSu2': self.writes_su2,
            'publishesPolyMesh': self.publishes_poly_mesh,
            'warnings': list(self.warnings),
            'calculation_version': EXPORT_VERSION,
            # DP-2240. Only a method other than Gmsh's own default, and only
            # when a renumbering is asked for, so a job that never chose one
            # keeps the digest it had (the runner reads a missing key as RCMK).
            **({'renumberMethod': self.renumber_method}
               if self.renumber and self.renumber_method != 'RCMK' else {}),
        }


@dataclass(frozen=True)
class CurveControl:
    control_id: str
    name: str
    scope_token: str
    mode: str
    segments: int
    law: str
    coefficient: float
    local_size: float
    order: int
    #: Plan 30 WP12. Whether the surfaces the scope names are made structured
    #: too. A transfinite curve alone only distributes nodes along an edge.
    transfinite_surface: bool = False
    #: Plan 31 CP-08. Put the small elements at the far end of the curve. The
    #: runner turns this into the sign Gmsh reads the direction from.
    reverse_grading: bool = False
    #: Plan 31 FC-C. The corner points Gmsh should interpolate between, empty
    #: to let it choose. Three or four tags; the runner checks they are on the
    #: face, because Gmsh does not and meshes something else instead.
    corner_points: tuple = ()
    surface_arrangement: str = 'left'

    @property
    def nodes(self) -> int:
        """What ``setTransfiniteCurve`` actually wants.

        F-26: the control is worded in elements and Gmsh counts nodes, and the
        runner passed the element count straight in, so a curve asked for ten
        segments came back with nine.
        """
        return self.segments + 1

    def to_dict(self) -> dict:
        return {
            'controlId': self.control_id, 'name': self.name,
            'scopeToken': self.scope_token, 'mode': self.mode,
            'segments': self.segments, 'nodes': self.nodes,
            'law': CURVE_LAW[self.law],
            'coefficient': self.coefficient, 'localSize': self.local_size,
            'reverseGrading': self.reverse_grading,
            'transfiniteSurface': self.transfinite_surface,
            'cornerPoints': list(self.corner_points),
            'surfaceArrangement': SURFACE_ARRANGEMENT[self.surface_arrangement],
            'order': self.order,
        }


@dataclass(frozen=True)
class VolumeControl:
    control_id: str
    name: str
    scope_token: str
    included: bool
    target_size: float | None
    transfinite: bool
    order: int

    def to_dict(self) -> dict:
        return {
            'controlId': self.control_id, 'name': self.name,
            'scopeToken': self.scope_token,
            'included': self.included, 'targetSize': self.target_size,
            'transfinite': self.transfinite, 'order': self.order,
        }


@dataclass(frozen=True)
class OptionOverrides:
    """The Gmsh options the user set from the option catalogue.

    Plan 41 GN2 (T-01, G3). Each row is ``(name, storage, value)``; the runner
    applies them after every page control, so what the user set is what Gmsh
    holds, and the ledger shows requested against effective.
    """

    rows: tuple = ()
    warnings: tuple[str, ...] = ()

    def to_list(self) -> list:
        return [{'name': name, 'storage': storage, 'value': value}
                for name, storage, value in self.rows]


@dataclass(frozen=True)
class JobIntent:
    """Everything the runner needs, and nothing it has to look up."""

    schema_version: int
    sizing: GlobalSizing
    algorithms: Algorithms
    parallel: Parallel
    healing: Healing
    quality: QualityThresholds
    layers: BoundaryLayers
    size_fields: SizeFieldPlan
    curve_controls: tuple[CurveControl, ...]
    volume_controls: tuple[VolumeControl, ...]
    periodic: PeriodicPlan
    dimensionality: Dimensionality = field(default_factory=Dimensionality)
    farfield: Farfield = field(default_factory=Farfield)
    #: Plan 31 FC-C. Structure asked of the model as a whole.
    structuring: Structuring = field(default_factory=Structuring)
    export: ExportSettings = field(default_factory=lambda: ExportSettings(
        target_solver='unselected', element_order=1,
        second_order_incomplete=False, mesh_format='msh2.2'))
    warnings: tuple[str, ...] = ()
    metadata: dict = field(default_factory=dict)
    #: Plan 41 GN2. Only written to the job when there is one, so a project
    #: that sets none derives the byte-identical job it always did.
    options: OptionOverrides = field(default_factory=OptionOverrides)
    #: Plan 41 GN6. The size fields built from any of Gmsh's field types,
    #: written to the job only when there are some.
    native_fields: NativeFields = field(default_factory=NativeFields)
    #: Plan 41 GN7. Size at picked points, written to the job only when there
    #: are some.
    point_sizes: PointSizes = field(default_factory=PointSizes)
    #: Plan 41 GN9. Embedded entities and per-entity meshing constraints,
    #: written to the job only when there are some.
    entity_controls: EntityControls = field(default_factory=EntityControls)
    #: Plan 41 GN8. Transfinite surfaces and volumes and automatic transfinite
    #: as stored rows, written to the job only when there are some.
    structure: Structure = field(default_factory=Structure)
    #: Plan 41 GN25f. The saved automatic size field as the background field
    #: (`sizeField/useAsBackground`): {directory, octree, key, ...}. Empty
    #: unless the project switched it on, and then not written to the job.
    automatic_field: dict = field(default_factory=dict)
    #: Plan 48 GM4 R1 (DP-4110). The ``.msh`` options the user chose, limited
    #: to the six the runner's export part writes; empty means "as before".
    msh_write: dict = field(default_factory=dict)
    #: Plan 48 GM4 R1 (DP-4111). The import-unit pins when the user unlocked
    #: them: ``{targetUnit, scaling, state}``. Empty while FoamMesh holds them.
    unit_pins: dict = field(default_factory=dict)
    #: Plan 48 GM7 (producer of ``intent['meshActions']``): the mesh actions a
    #: job plays after its last pass, ``({'action': id, 'values': {...}}, ...)``.
    mesh_actions: tuple = ()
    #: Plan 49 SR5 (DP-5783). The surface roles and relations of this
    #: revision's prepared patches (``core/gmsh/surface_roles``). Written only
    #: when a surface is more than a plain external boundary, so a project
    #: with no authored role derives the byte-identical job it always did,
    #: and part of the digest, so a changed role makes the last run stale.
    surface_intent: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        document = self._base_dict()
        if self.surface_intent:
            document['surfaceIntent'] = copy.deepcopy(
                dict(self.surface_intent))
        if self.msh_write or self.unit_pins:
            document['export'] = dict(
                document['export'],
                **({'mshWrite': dict(self.msh_write)}
                   if self.msh_write else {}),
                **({'unitPins': dict(self.unit_pins)}
                   if self.unit_pins else {}))
        if self.mesh_actions:
            document['meshActions'] = [dict(item) for item in self.mesh_actions]
        if self.options.rows:
            document['options'] = self.options.to_list()
        if self.native_fields.nodes:
            document['nativeFields'] = self.native_fields.to_list()
        if self.point_sizes.rows:
            document['pointSizes'] = self.point_sizes.to_list()
        if self.entity_controls.ops:
            document['entityControls'] = self.entity_controls.to_list()
        if self.structure.ops:
            document['structure'] = self.structure.to_list()
        if self.farfield.growth:
            # Beside the farfield, not in it: another size is no reason to
            # import the geometry again.
            document['domainGrowth'] = dict(self.farfield.growth)
        if self.automatic_field:
            document['automaticField'] = dict(self.automatic_field)
        return document

    def _base_dict(self) -> dict:
        return {
            'schemaVersion': self.schema_version,
            'sizing': self.sizing.to_dict(),
            'algorithms': self.algorithms.to_dict(),
            'parallel': self.parallel.to_dict(),
            'healing': self.healing.to_dict(),
            'quality': self.quality.to_dict(),
            'layers': self.layers.to_dict(),
            'sizeFields': self.size_fields.to_dict(),
            'curveControls': [item.to_dict() for item in self.curve_controls],
            'volumeControls': [item.to_dict() for item in self.volume_controls],
            'periodic': self.periodic.to_dict(),
            'dimensionality': self.dimensionality.to_dict(),
            'farfield': self.farfield.to_dict(),
            'structuring': self.structuring.to_dict(),
            'export': self.export.to_dict(),
            'warnings': list(self.warnings),
            'metadata': dict(self.metadata),
        }

    @property
    def digest(self) -> str:
        """Content hash of the job, excluding volatile metadata."""
        document = self.to_dict()
        document.pop('metadata', None)
        encoded = json.dumps(
            document, sort_keys=True, separators=(',', ':')).encode()
        return hashlib.sha256(encoded).hexdigest()

    def derived_settings_by_task(self) -> dict:
        """The derived values each planned task should carry."""
        return {
            'gmsh.describe_geometry': {
                'healing': self.healing.to_dict(),
                'farfield': self.farfield.to_dict(),
                'dimensionality': self.dimensionality.to_dict()},
            'gmsh.global_sizing': {
                'sizing': self.sizing.to_dict(),
                'algorithms': self.algorithms.to_dict(),
                'parallel': self.parallel.to_dict(),
            },
            'gmsh.size_fields': {'sizeFields': self.size_fields.to_dict(),
                                 'nativeFields': self.native_fields.to_list(),
                                 'pointSizes': self.point_sizes.to_list()},
            'gmsh.curve_controls': {
                'curveControls': [item.to_dict() for item in self.curve_controls]},
            'gmsh.volume_controls': {
                'volumeControls': [item.to_dict() for item in self.volume_controls],
                'structuring': self.structuring.to_dict(),
                'entityControls': self.entity_controls.to_list(),
                'structure': self.structure.to_list()},
            'gmsh.boundary_layers': {'layers': self.layers.to_dict()},
            'gmsh.periodic': {'periodic': self.periodic.to_dict()},
            'gmsh.compute': {
                'quality': self.quality.to_dict(),
                'export': self.export.to_dict(),
                'jobDigest': self.digest,
            },
        }

    def derived_warnings_by_task(self) -> dict:
        """Which task's page each derivation warning belongs on.

        Plan 26 WP2.1. ``warnings`` accumulated correctly from the start and
        rode into the job -- and no view read it, so a clamped size, a dropped
        periodic pair or a thread count the volume algorithm ignores reached
        the user as silence. Attribution mirrors
        :meth:`derived_settings_by_task` so a control and the warning about
        that control land on the same page.

        The thread warning is attributed to Global Sizing rather than to a
        parallel page because that is where both controls live: the algorithm
        and the thread count sit on one page with nothing linking them, which
        is the defect (P4).
        """
        by_task = {
            'gmsh.describe_geometry': list(self.healing.warnings)
            + list(self.dimensionality.warnings),
            'gmsh.global_sizing': list(self.sizing.warnings),
            'gmsh.size_fields': list(self.size_fields.warnings)
            + list(self.native_fields.warnings),
            'gmsh.boundary_layers': list(self.layers.warnings),
            'gmsh.periodic': list(self.periodic.warnings),
            'gmsh.compute': list(self.export.warnings)
            + list(self.options.warnings),
        }
        # DP-612 (field audit 0924 gmsh-sizing D4): a local-size curve row
        # that "From points" switches off belongs to both pages involved.
        curve_texts = curve_size_warnings(self.curve_controls, self.sizing)
        if curve_texts:
            by_task['gmsh.curve_controls'] = list(curve_texts)
            by_task['gmsh.global_sizing'].extend(curve_texts)
        attributed = {text for texts in by_task.values() for text in texts}
        # Anything raised by the derivation itself rather than by a component
        # -- the threading warning today -- belongs where its controls are.
        by_task['gmsh.global_sizing'].extend(
            text for text in self.warnings if text not in attributed)
        return {task_id: tuple(texts) for task_id, texts in by_task.items()
                if texts}


def configured_tasks(intent) -> frozenset:
    """Which optional Gmsh tasks the configuration in one job asks for.

    DP-228. The recorder used to decide that an optional task was unused from
    the graph state alone. MEASURED on the `workflow-ux-20260915` audit: the
    Boundary layers page was saved with three layers on a named patch, the
    save was refused as locked by prerequisites and reported to the user as
    `Settings saved`, the run then grew 7,914 prisms, and the record read
    `gmsh.boundary_layers: skipped` because the task was still READY. What a
    run used is a property of the job the run consumed, so it is read off the
    job.

    Each test here is the test the runner itself makes. `apply_boundary_layers`
    in `src/resources/gmsh/runner_v1.py` returns before it builds anything
    unless `layers.enabled`; the other four are empty collections, which the
    runner walks zero times. The keys are the ones :meth:`JobIntent.to_dict`
    writes, and the task ids are the ones
    :meth:`JobIntent.derived_settings_by_task` already attributes them to.

    `intent` is whatever the job document carried, which may be nothing at all
    on a job written by an older build, so every lookup is defended: an
    unreadable intent names no task and the recorder falls back on the graph.
    """
    if not isinstance(intent, dict):
        return frozenset()

    def block(key):
        value = intent.get(key)
        return value if isinstance(value, dict) else {}

    asked = {
        'gmsh.size_fields': bool(block('sizeFields').get('fields')
                                 or intent.get('nativeFields')
                                 or intent.get('pointSizes')),
        'gmsh.curve_controls': bool(intent.get('curveControls')),
        'gmsh.volume_controls': bool(
            intent.get('volumeControls')
            or block('structuring').get('automatic')
            or block('structuring').get('transfiniteTri')
            or intent.get('entityControls')
            or intent.get('structure')),
        'gmsh.boundary_layers': bool(block('layers').get('enabled')),
        'gmsh.periodic': bool(block('periodic').get('pairs')),
    }
    return frozenset(task_id for task_id, used in asked.items() if used)


#: DP-1471. The three methods Gmsh 4.15.2's computeRenumbering documents,
#: keyed by the stored (lower-case) value, valued by the name Gmsh takes.
RENUMBER_METHOD = {'rcmk': 'RCMK', 'hilbert': 'Hilbert', 'metis': 'Metis'}


def _enum(value, default=''):
    if value is None:
        return default
    return str(getattr(value, 'value', value)).split('.')[-1].lower()


def _rows(value):
    if isinstance(value, dict):
        return tuple(
            dict(item, control_id=str(key))
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            if isinstance(item, dict))
    if isinstance(value, (list, tuple)):
        return tuple(dict(item) for item in value if isinstance(item, dict))
    return ()


#: DP-628. Said whenever hexahedra are asked for. It is a caution, not a
#: refusal: the same geometry passed at a finer size.
HEXAHEDRAL_ON_CURVES = (
    'hexahedra are made by subdividing the tetrahedra, and on a curved '
    'surface at a coarse size that can turn a cell inside out: on a box with '
    'a spherical hole at 0.2 mm, one of 5500 hexahedra came out inverted. '
    'checkMesh accepted that mesh, but the quality check refuses an inverted '
    'cell and the refusal cannot be waived. A smaller size on the curved '
    'faces avoided it (0.12 mm passed).')


def derive_structuring(values: dict,
                       target_solver: str = 'unselected') -> Structuring:
    """Whether the run asks Gmsh to structure what it can by itself.

    Plan 41 GN2 (DP-1395, G2). ``setTransfiniteAutomatic`` recombines as part
    of its work -- on a unit box it produced 125 hexahedra behind 150
    quadrilateral boundary faces. It used to be switched off here for every
    target but SU2. The Gmsh route is a mesher in its own right: the request
    reaches Gmsh as made, and the export that cannot take the result says so.
    ``target_solver`` is accepted and ignored.
    """
    values = dict(values or {})
    # No guard on the triangular setting: it changes how a three-sided face
    # is filled, not what family it is filled with. MEASURED: 120 triangles
    # became 64, and both counts are triangles.
    return Structuring(automatic=bool(values.get('automatic', False)),
                       transfinite_tri=bool(values.get('transfiniteTri', False)))


def derive_algorithms(values: dict,
                      target_solver: str = 'unselected',
                      *, automatic_structuring: bool = False) -> Algorithms:
    values = dict(values or {})
    surface = _enum(values.get('surface'), 'frontal_delaunay')
    volume = _enum(values.get('volume'), 'delaunay')
    cell_shape = _enum(values.get('cellShape'), 'tetrahedral')
    if surface not in SURFACE_ALGORITHM:
        raise PlanDerivationError(
            f'unknown surface algorithm {surface!r}; expected one of '
            f'{", ".join(sorted(SURFACE_ALGORITHM))}')
    if volume not in VOLUME_ALGORITHM:
        raise PlanDerivationError(
            f'unknown volume algorithm {volume!r}; expected one of '
            f'{", ".join(sorted(VOLUME_ALGORITHM))}')
    if cell_shape not in CELL_SHAPE:
        raise PlanDerivationError(
            f'unknown cell shape {cell_shape!r}; expected one of '
            f'{", ".join(sorted(CELL_SHAPE))}')
    recombine = bool(values.get('recombine', False))
    recombiner = _enum(values.get('recombinationAlgorithm'), 'blossom')
    if recombiner not in RECOMBINATION_ALGORITHM:
        raise PlanDerivationError(
            f'unknown recombination algorithm {recombiner!r}; expected one of '
            f'{", ".join(sorted(RECOMBINATION_ALGORITHM))}')
    split = bool(values.get('splitQuadrangles', False))
    fallback = bool(values.get('algorithmFallback', True))
    warnings: tuple = ()
    if cell_shape == 'hexahedral':
        # DP-628 (field audit 0924 gmsh-generate-export D5). See
        # GmshCellShape: subdivision can invert a cell on a curved face.
        warnings += (HEXAHEDRAL_ON_CURVES,)
    if split and not recombine:
        # A control that changes nothing must say so rather than sit on the
        # page looking as though it did something.
        split = False
        warnings += (
            'splitting quadrangles back into triangles was requested but '
            'nothing recombines them in the first place; the surfaces are '
            'meshed as triangles already, so the setting was not applied.',)
    # Plan 41 GN2 (DP-1395, G2). Recombination, the quad surface algorithms and
    # automatic structuring used to be cleared here for every target but SU2,
    # swapping the user's choice for another with a warning. They reach Gmsh as
    # chosen, and the publisher judges the mesh that was made (DP-7675). ``target_solver`` is accepted and ignored.
    return Algorithms(surface=surface, volume=volume, cell_shape=cell_shape,
                      recombine=recombine, recombination_algorithm=recombiner,
                      fallback=fallback,
                      max_retries=_max_retries(values, fallback),
                      split_quadrangles=split,
                      automatic_structuring=bool(automatic_structuring),
                      warnings=warnings)


def _max_retries(values: dict, fallback: bool) -> int:
    """``Mesh.MaxRetries`` (Plan 48 DP-2952). With no number stored -- a
    values dict written before the field -- it is what the fallback box gave:
    10 ticked, 0 unticked. A stored project gets that from migrateDocument."""
    raw = values.get('maxRetries')
    if raw is None or str(raw).strip() == '':
        return 10 if fallback else 0
    try:
        number = int(float(str(raw).strip()))
    except ValueError:
        raise PlanDerivationError(
            f'meshing retries {raw!r} is not a whole number') from None
    if number < 0:
        raise PlanDerivationError(
            f'meshing retries {number} is below 0, the floor Gmsh has')
    return number


#: Plan 31 CP-08 item 7. The three answers to "the cut left a pocket inside
#: the geometry", kept here so the page, the job and the runner cannot each
#: invent their own spelling.
SEALED_CAVITY_POLICIES = ('discard', 'keep', 'refuse')


def derive_farfield(values: dict, bbox=None) -> Farfield:
    """The farfield the job asks for, refused here when it cannot be built.

    Plan 37 UF13. The shape and its dimensions are read through the shared
    specification, so an invalid one (a zero radius, a zero axis) is refused
    with the leaf it is about, before a run directory exists. With the model
    bounds in hand, a sphere or cylinder that does not contain every body
    with clearance is refused too -- the runner checks again against the
    bounds the CAD kernel reports, but a user should not wait for WSL to be
    told a radius is too small.
    """
    from foammesh.core.mesh.farfield_spec import FarfieldSpec, primitives

    values = dict(values or {})
    enabled = bool(values.get('enabled', False))
    padding = float(values.get('padding', 2.0) or 0.0)
    shape = _enum(values.get('shape'), 'box')
    spec = FarfieldSpec.from_values(dict(values, enabled=enabled))
    if enabled and shape == 'box' and padding <= 0 and not spec.sided:
        raise PlanDerivationError(
            'the farfield padding must be greater than zero; a box the size '
            'of the geometry has no room for flow around it')
    policy = _enum(values.get('sealedCavities'), 'discard')
    if policy not in SEALED_CAVITY_POLICIES:
        raise PlanDerivationError(
            f'unknown sealed-cavity policy {policy!r}; expected one of '
            + ', '.join(SEALED_CAVITY_POLICIES))
    if enabled:
        problems = spec.problems()
        if problems:
            raise PlanDerivationError(problems[0])
        bounds = _bounds_of(bbox)
        if bounds is not None:
            try:
                spec.resolve(bounds)
            except primitives().FarfieldError as error:
                raise PlanDerivationError(str(error)) from error
    return Farfield(enabled=enabled, padding=padding, sealed_cavities=policy,
                    shape=spec.shape, centre_mode=spec.centre_mode,
                    centre=tuple(spec.centre), radius=spec.radius,
                    length=spec.length, axis=tuple(spec.axis),
                    each_side=spec.each_side, sides=spec.sides)


def _sized_for_domain(sizing, farfield: Farfield, bounds, proposed: bool,
                      gradation) -> tuple:
    """DP-7715. *sizing* and *farfield* with the size of the outer domain.

    A target size nobody typed grows away from the bodies; the page says how
    many cells fill the domain, and a size whose cells need more RAM than is
    free is refused, as it is without an outer domain.
    """
    from foammesh.support.resource_budget import mesher_memory_refusal

    from . import domain_growth

    size, factor = sizing.target_size, sizing.size_factor
    open_size = proposed or sizing.sources.get('targetSize') == 'derived'
    growth = domain_growth.of(farfield, bounds, size, gradation) \
        if open_size else {}
    # Size fields only add to this count.
    cells = domain_growth.count(
        farfield.spec().resolve(bounds), bounds, size * factor,
        domain_growth.scaled(growth, factor) if growth else None)
    refusal = mesher_memory_refusal('gmsh', cells)
    if refusal is not None:
        raise SizingError(
            f'a target size of {size * factor:.6g} m fills the outer '
            f'domain with roughly {cells:,} cells: {refusal}; increase '
            'the target size or make the outer domain smaller')
    said = domain_growth.note(farfield, bounds, size, growth, factor=factor,
                              proposed=proposed)
    if said:
        sizing = replace(sizing, warnings=(*sizing.warnings, said))
    return sizing, replace(farfield, growth=growth)


def _bounds_of(bbox):
    """``bbox`` in Gmsh order, or ``None`` when there is none to check."""
    if bbox is None:
        return None
    try:
        return tuple(float(getattr(bbox, key)) for key in (
            'xmin', 'ymin', 'zmin', 'xmax', 'ymax', 'zmax'))
    except (AttributeError, TypeError, ValueError):
        return None


def size_fields_outside(native, bbox, farfield: Farfield) -> tuple[str, ...]:
    """One sentence for each size field that ends before the mesh begins.

    DP-7545. A box or a ball outside the model sizes nothing, and nothing
    said so: a box left behind by a move of the geometry gave 5,123 cells for
    8,651.
    """
    from foammesh.core.geometry import tied
    from foammesh.core.mesh.farfield_spec import FarfieldSpec

    bounds = _bounds_of(bbox)
    if bounds is None:
        return ()
    low, high = bounds[:3], bounds[3:]
    if farfield.enabled:
        found = FarfieldSpec.from_values(
            dict(native.get('farfield') or {}, enabled=True)).resolve(bounds)
        if found['shape'] == 'box':
            low = found['origin']
            high = [a + b for a, b in zip(low, found['span'])]
        else:
            reach = found['radius'] + found.get('length', 0.0) / 2.0
            low = [value - reach for value in found['centre']]
            high = [value + reach for value in found['centre']]
    return tuple(
        f'{name} sizes nothing: it lies outside the volume to mesh. Move it, '
        'or set its size and position again'
        for name in tied.outside({'gmsh': native}, low, high, route='gmsh'))


def farfield_role_conflicts(rows, farfield: Farfield) -> tuple[str, ...]:
    """Volume roles the farfield cut cannot keep, one sentence each.

    Plan 37 UF13. The cut subtracts every imported solid from the primitive
    (``occ.cut`` with the tool removed), so what is left is the fluid around
    the bodies and none of the bodies themselves. A volume typed ``solid``
    (a CHT region) or ``fluid`` names a body that will not exist, and a run
    would publish a mesh without the region the case was typed for. An
    excluded body is consistent with the cut -- it was going to be left out
    -- and a sizing-only control is refused by the runner's scope check
    after the cut, as before.
    """
    if not farfield.enabled:
        return ()
    conflicts = []
    for index, row in enumerate(rows or ()):
        row = dict(row or {})
        if not bool(row.get('enabled', True)):
            continue
        if not bool(row.get('included', True)):
            continue
        kind = _enum(row.get('volumeType'), '')
        if kind not in ('fluid', 'solid'):
            continue
        name = str(row.get('name') or f'volume-{index}')
        conflicts.append(
            f'volume {name!r} is typed {kind}, but the farfield '
            f'{farfield.shape} cuts every imported solid out of the domain, '
            'so no body survives to carry that type. Turn the farfield off '
            'to mesh the bodies as regions, or clear the type to mesh the '
            'flow around them')
    return tuple(conflicts)


def resolve_parallel_threads(resource_policy, *, requested: int = 0) -> int:
    """How many threads the execution policy gives this Gmsh run.

    Plan 33 SETUP-03 / DP-X2. The runner reads ``intent.parallel.threads`` into
    ``General.NumThreads``, and that number came from ``gmsh/parallel/threads``
    alone -- then a schema default of 1 that no control in the application wrote.
    MEASURED: every Gmsh mesh started from the window ran on one thread, on a
    machine with sixteen, with the core control on the page reading whatever
    the user had set. The count is asked of the shared policy function so that
    the page, the plan and the job cannot answer differently.
    """
    from foammesh.core.execution.resources import (
        effective_cpu_count, meshing_cpu_count, meshing_host,
    )

    # DP-1233. Auto was this process's logical CPUs capped at 64. Gmsh runs
    # in WSL, so Auto is that host's cores less one (``meshing_cpu_count``,
    # the snappy rule's thread form), and there is no thread cap: a count
    # asked for is clamped only by the CPUs the host has.
    host = meshing_host()
    cpu = meshing_cpu_count(resource_policy, engine='gmsh',
                            requested=max(0, int(requested or 0)), host=host)
    if cpu.auto:
        return max(1, int(cpu.count))
    return max(1, int(effective_cpu_count(
        resource_policy, requested=cpu.count, facts=host.resource_facts())))


def derive_parallel(values: dict, algorithms: Algorithms | None = None,
                    resource_policy=None) -> Parallel:
    # Plan 29 WP8. The fallback is the shipped schema default, not a number
    # chosen here: this line used to say 4 while the schema said 1 and the page
    # said 1, so a project that never touched the control derived a job nobody
    # had asked for.
    default = int(_schema_default('gmsh', 'parallel', 'threads', fallback=0) or 0)
    # Plan 48 DP-2952. 0 is Gmsh's own "automatic" (Mesh.MaxNumThreads*
    # minimum is 0), so a typed 0 is kept as a request for automatic, not
    # replaced by the default.
    typed = dict(values or {}).get('threads', default)
    threads = default if typed is None else int(typed)
    if bool(dict(values or {}).get('reproducible')):
        # Plan 48 ST (DP-4605). One thread, whatever the count typed or the
        # execution policy would give: the point is the same mesh each run.
        return Parallel(threads=1, volume_threaded=True, reproducible=True)
    if threads == 0 and resource_policy is None:
        resource_policy = {}
    if resource_policy is not None:
        # A saved thread count is a request and is clamped; 0, the default,
        # is nobody having asked, and then the execution policy decides.
        # Either way one function answers. DP-8915: 1 is a request too.
        threads = resolve_parallel_threads(
            resource_policy, requested=max(0, threads))
    if threads < 1:
        raise PlanDerivationError(f'threads {threads} is below 1')
    volume_threaded = (algorithms is None
                       or algorithms.volume in THREADED_VOLUME_ALGORITHMS)
    stages = _stage_threads(values)
    if str(dict(resource_policy or {}).get('mode') or '').split('.')[-1]             .lower() == 'serial':
        # Mesh setup asked for a serial run: no stage threads.
        stages = (0, 0, 0)
    return Parallel(threads=threads, volume_threaded=volume_threaded,
                    curve_threads=stages[0], surface_threads=stages[1],
                    volume_threads=stages[2])


def _stage_threads(values) -> tuple[int, int, int]:
    """Plan 48 DP-2952. The curve, surface and volume counts; 0 (or none
    stored) is automatic. Below 0 is refused: Gmsh's floor is 0."""
    values = dict(values or {})
    out = []
    for key, words in (('curveThreads', 'curve'), ('surfaceThreads', 'surface'),
                       ('volumeThreads', 'volume')):
        raw = values.get(key)
        if raw is None or str(raw).strip() == '':
            out.append(0)
            continue
        try:
            number = int(float(str(raw).strip()))
        except ValueError:
            raise PlanDerivationError(
                f'{words} threads {raw!r} is not a whole number') from None
        if number < 0:
            raise PlanDerivationError(
                f'{words} threads {number} is below 0 (0 is automatic)')
        out.append(number)
    return tuple(out)


def derive_export(values: dict, target_solver: str = 'unselected',
                  ) -> ExportSettings:
    """Element order and output format for the case's target solver.

    Plan 29 WP8, corrected by Plan 30 WP-07, Plan 31 CP-01 and Plan 41 GN2.
    The mesh is made at the order the user chose. What the target decides is
    which files are written beside the native MSH, and a file the target's
    reader cannot take is not written and the reason is said
    (:func:`export_refusals`): the refusal is at the export, never upstream
    (G2).

    The format follows from the target, not from the order: an SU2 case is
    given Gmsh's own ``.su2`` writer, because that file is what the solver
    consumes (``write_job`` adds ``su2`` to the requested formats when it sees
    this value). The native ``.msh`` is written beside it either way, at the
    one version this application reads.

    DP-7675. No choice of algorithm declines an OpenFOAM mesh. MEASURED on
    Gmsh 4.15.2: a box, an L block, a cylinder, a sphere and a box around a
    body publish with their surfaces recombined and pass checkMesh. Where the
    mesh made is no good, the publisher refuses it for what is wrong with it.
    """
    values = dict(values or {})
    solver = solver_token(target_solver)
    try:
        order = int(values.get('elementOrder', 1) or 1)
    except (TypeError, ValueError):
        raise PlanDerivationError(
            f'element order {values.get("elementOrder")!r} is not a number')
    if order not in MESHER_ELEMENT_ORDERS:
        raise PlanDerivationError(
            f'element order {order} is outside 1-10; Gmsh sets orders '
            '1 to 10')
    incomplete = bool(values.get('secondOrderIncomplete', False))
    straight_midsides = bool(values.get('secondOrderLinear', False))
    renumber = bool(values.get('renumber', False))
    method_key = _enum(values.get('renumberMethod'), 'rcmk')
    if method_key not in RENUMBER_METHOD:
        raise PlanDerivationError(
            f'unknown renumbering method {method_key!r}; Gmsh 4.15.2 has '
            f'{", ".join(RENUMBER_METHOD.values())}')

    warnings: list[str] = []
    refusals = export_refusals(solver, order)
    declined_order = order not in exporter_element_orders(solver)
    if refusals:
        warnings.extend(refusals)
    # The SU2 file is written only where the target's reader can take it.
    mesh_format = ('su2' if solver == 'su2' and not declined_order
                   else 'msh2.2')
    if order != 2:
        incomplete = False
        straight_midsides = False
    # Plan 31 FC-D. MSH 2.2's writer discards a renumbering (measured: widest
    # node-number spread 458 before, 129 after in the SU2 file and in MSH 4.1,
    # 458 again in MSH 2.2). Plan 41 GN2: the request is NOT cleared here for
    # the route it is on -- it reaches the runner as set, and the runner says,
    # in the ledger, that the file it wrote cannot carry the numbering.
    if renumber and mesh_format != 'su2':
        warnings.append(
            'node renumbering was requested; this run writes MSH 2.2, whose '
            'writer numbers nodes in storage order, so the renumbering is '
            'not in that file (the SU2 file and MSH 4.1 carry it). The run '
            'records what it could carry.')
    return ExportSettings(target_solver=solver, element_order=order,
                          second_order_incomplete=incomplete,
                          second_order_linear=straight_midsides,
                          renumber=renumber,
                          renumber_method=RENUMBER_METHOD[method_key],
                          mesh_format=mesh_format, warnings=tuple(warnings))


def derive_corner_points(raw, name: str) -> tuple:
    """The corner tags a curve control names, as integers.

    Plan 31 FC-C. The field is free text because a corner is a point tag and
    there is nothing else to pick it with yet; everything after this point in
    the pipeline sees a tuple of integers or nothing at all.

    Three or four tags, because that is what ``setTransfiniteSurface`` takes.
    Anything else is refused here rather than in the runner, so the user reads
    it while they can still fix it.
    """
    if raw in (None, '', ()):
        return ()
    if isinstance(raw, (list, tuple)):
        tokens = [str(item).strip() for item in raw]
    else:
        tokens = [item.strip() for item in
                  str(raw).replace(';', ',').replace(' ', ',').split(',')]
    tokens = [item for item in tokens if item]
    if not tokens:
        return ()
    corners = []
    for token in tokens:
        try:
            corners.append(int(token))
        except (TypeError, ValueError):
            raise PlanDerivationError(
                f'curve control {name!r} names {token!r} as a corner, and a '
                'corner is a point tag, which is a whole number')
    if len(set(corners)) != len(corners):
        raise PlanDerivationError(
            f'curve control {name!r} names the same corner twice; a '
            'transfinite surface interpolates between distinct corners')
    if len(corners) not in (3, 4):
        raise PlanDerivationError(
            f'curve control {name!r} names '
            f'{count_text(len(corners), "corner")}; a '
            'transfinite surface interpolates between three or four')
    return tuple(corners)


def curve_size_warnings(curves, sizing) -> tuple[str, ...]:
    """DP-612 (field audit 0924 gmsh-sizing D4). Local sizes nobody will see.

    A curve row in local-size mode sets a size on its end points, and Gmsh
    reads point sizes only while Mesh.MeshSizeFromPoints is on. With "From
    points" unticked the row does nothing, so the runner skips it; this says
    so before the job runs.
    """
    if sizing.from_points:
        return ()
    return tuple(
        f'curve control {curve.name!r} sets a local size, which Gmsh reads '
        'only while "From points" is ticked on the Sizing page; it is '
        'off, so the row will be skipped'
        for curve in curves if curve.mode == 'size')


def sizes_over_the_target(size_fields, curves, volumes, sizing, growth,
                          options) -> tuple:
    """DP-9485. The rows that ask for more than the largest size of the mesh.

    ``Mesh.MeshSizeMax`` is the target size (with an outer domain, the size
    of a cell there; with a row of the Options list, that), and Gmsh cuts
    every size to it. Returns their names and what is said of them.
    """
    largest = float((growth or {}).get('far') or sizing.target_size or 0.0)
    for row in options.rows:
        if row[0] == 'Mesh.MeshSizeMax':
            largest, growth = float(row[2]), None
    if largest <= 0:
        return (), ''
    asked = [
        *((row.name, row.size_inside) for row in size_fields.fields
          if row.field_type != 'math_eval'),
        *((row.name, row.local_size) for row in curves
          if row.mode == 'size'),
        *((row.name, row.target_size) for row in volumes
          if row.included and row.target_size)]
    over = [name for name, size in asked
            if float(size or 0.0) > largest * (1.0 + 1e-9)]
    return over, field_graph_module().over_the_target(
        over, largest, bool(growth)) if over else ''


def derive_curve_controls(rows) -> tuple[CurveControl, ...]:
    derived = []
    for index, row in enumerate(rows or ()):
        row = dict(row or {})
        if not bool(row.get('enabled', True)):
            continue
        mode = _enum(row.get('mode'), 'transfinite')
        if mode == 'none':
            continue
        if mode not in {'transfinite', 'size'}:
            raise PlanDerivationError(f'unknown curve mode {mode!r}')
        law = _enum(row.get('law'), 'progression')
        if law not in CURVE_LAW:
            raise PlanDerivationError(
                f'unknown transfinite law {law!r}; expected one of '
                f'{", ".join(sorted(CURVE_LAW))}')
        control_id = str(row.get('control_id') or row.get('controlId') or index)
        name = str(row.get('name') or f'curve-{control_id}')
        scope = str(row.get('scopeToken') or row.get('scope_token') or '').strip()
        if not scope:
            raise PlanDerivationError(
                f'curve control {name!r} needs a prepared geometry scope')
        segments = int(row.get('segments', 10) or 0)
        if mode == 'transfinite' and segments < 1:
            raise PlanDerivationError(
                f'curve control {name!r} needs at least one segment')
        local = float(row.get('localSize', 0.0) or 0.0)
        if mode == 'size' and local <= 0:
            raise PlanDerivationError(
                f'curve control {name!r} sets a local size, so it must be positive')
        corners = derive_corner_points(
            row.get('cornerPoints', row.get('corner_points')), name)
        arrangement = _enum(row.get('surfaceArrangement'), 'left')
        if arrangement not in SURFACE_ARRANGEMENT:
            raise PlanDerivationError(
                f'unknown surface arrangement {arrangement!r}; expected one '
                f'of {", ".join(sorted(SURFACE_ARRANGEMENT))}')
        structured_surface = (mode == 'transfinite' and bool(
            row.get('transfiniteSurface',
                    row.get('transfinite_surface', False))))
        if corners and not structured_surface:
            raise PlanDerivationError(
                f'curve control {name!r} names corner points, which say how '
                'to interpolate a structured surface, but does not ask for '
                'one; tick the structured surface or clear the corners')
        derived.append(CurveControl(
            control_id=control_id, name=name, scope_token=scope, mode=mode,
            segments=segments, law=law,
            coefficient=float(row.get('coefficient', 1.0) or 1.0),
            local_size=local, order=int(row.get('priority', 0) or 0),
            reverse_grading=bool(row.get('reverseGrading',
                                         row.get('reverse_grading', False))),
            transfinite_surface=structured_surface,
            corner_points=corners, surface_arrangement=arrangement))
    return tuple(sorted(derived, key=lambda item: (-item.order, item.name)))


def derive_volume_controls(rows) -> tuple[VolumeControl, ...]:
    derived = []
    for index, row in enumerate(rows or ()):
        row = dict(row or {})
        if not bool(row.get('enabled', True)):
            continue
        control_id = str(row.get('control_id') or row.get('controlId') or index)
        name = str(row.get('name') or f'volume-{control_id}')
        scope = str(row.get('scopeToken') or row.get('scope_token') or '').strip()
        if not scope:
            raise PlanDerivationError(
                f'volume control {name!r} needs a prepared geometry scope')
        raw_size = row.get('targetSize')
        target = None if raw_size in (None, '') else float(raw_size)
        if target is not None and target <= 0:
            raise PlanDerivationError(
                f'volume control {name!r} needs a positive target size')
        derived.append(VolumeControl(
            control_id=control_id, name=name, scope_token=scope,
            included=bool(row.get('included', True)),
            target_size=target, transfinite=bool(row.get('transfinite', False)),
            order=int(row.get('priority', 0) or 0)))
    return tuple(sorted(derived, key=lambda item: (-item.order, item.name)))


def derive_option_overrides(values) -> OptionOverrides:
    """The catalogue options the user set, validated before any run.

    Plan 41 GN2. A name the build does not have, a read-only option and an
    enum value Gmsh would silently rewrite are refused here with the reason
    (``option_catalogue.OptionRefusal``), so the page tells the user while they
    can still fix it and not after the mesher has run.
    """
    from .option_catalogue import (
        OptionRefusal, overrides_from_text, resolve_overrides,
        with_startup_defaults)

    values = dict(values or {})
    try:
        # Plan 48 DP-2956. The start-up defaults lie under the project's own
        # values; the project's win.
        mapping = with_startup_defaults(
            overrides_from_text(values.get('overrides')))
        rows, warnings = resolve_overrides(mapping)
    except OptionRefusal as error:
        raise PlanDerivationError(f'Gmsh options: {error}') from None
    return OptionOverrides(rows=rows, warnings=warnings)


#: The ``.msh`` options the runner's export part writes (``MshChoice``).
MSH_WRITE_OPTIONS = ('Mesh.MshFileVersion', 'Mesh.Binary', 'Mesh.SaveAll',
                     'Mesh.SaveParametric', 'Mesh.PartitionSplitMeshFiles',
                     'Mesh.SaveElementTagType')


def _stored_overrides(values) -> dict:
    from .option_catalogue import overrides_from_text, with_startup_defaults
    try:
        return dict(with_startup_defaults(
            overrides_from_text(dict(values or {}).get('overrides'))))
    except Exception:                                        # noqa: BLE001
        return {}                      # derive_option_overrides says why


def _msh_write_choice(values) -> dict:
    """Plan 48 GM4 R1 (DP-4110). The user's ``.msh`` options, as chosen."""
    stored = _stored_overrides(values)
    return {name: stored[name] for name in MSH_WRITE_OPTIONS if name in stored}


def _unit_pin_request(values) -> dict:
    """Plan 48 GM4 R1 (DP-4111). The unlocked unit pins, or ``{}``."""
    from .export_writers import unit_pin_rows
    rows = unit_pin_rows(_stored_overrides(values))
    if not any(row['unlocked'] for row in rows):
        return {}
    unit, scaling = rows
    return {'targetUnit': str(unit['value']), 'scaling': float(scaling['value']),
            'state': unit['state']}


#: The ids ``runner_parts/mesh.py`` plays after the last mesh pass.
MESH_JOB_ACTIONS = (
    'set_order', 'regularize', 'reverse_elements', 'reverse_entities',
    'delete_elements', 'delete_entity_mesh', 'reclassify_subset',
    'optimize_quad_topology', 'untangle_geometry')


def derive_mesh_actions(values) -> tuple:
    """Plan 48 GM7. The stored mesh actions, checked before a run.

    ``values`` is a list of ``{'action': id, 'values': {...}}``, the JSON text
    of one, or ``{'rows': ...}`` of either (the way the other stored lists
    travel).
    """
    values = getattr(values, 'value', values)
    if isinstance(values, dict):
        values = values.get('rows')
    if isinstance(values, str):
        if not values.strip():
            return ()
        try:
            values = json.loads(values)
        except ValueError as error:
            raise PlanDerivationError(
                f'Gmsh mesh actions: not valid JSON: {error}') from None
    if not values:
        return ()
    if not isinstance(values, (list, tuple)):
        raise PlanDerivationError('Gmsh mesh actions: not a list')
    rows = []
    for item in values:
        if (not isinstance(item, dict)
                or item.get('action') not in MESH_JOB_ACTIONS):
            raise PlanDerivationError(
                f'Gmsh mesh action {item!r} is not one of '
                + ', '.join(MESH_JOB_ACTIONS))
        rows.append({'action': item['action'],
                     'values': dict(item.get('values') or {})})
    return tuple(rows)


def derive_point_sizes(values) -> PointSizes:
    """The sizes at picked points, checked before a run (Plan 41 GN7)."""
    from .point_sizes import PointSizeRefusal, rows_from_text, validate

    values = dict(values or {})
    try:
        return validate(rows_from_text(values.get('rows')))
    except PointSizeRefusal as error:
        raise PlanDerivationError(f'Gmsh point sizes: {error}') from None


def _require_same_bodies(rows, prepared_geometry, field_id: str) -> None:
    """DP-7581. Refuse rows whose tags moved to another body."""
    from .picked_bodies import bodies_of_prepared, refusal

    if rows and prepared_geometry is not None:
        reason = refusal(rows, bodies_of_prepared(prepared_geometry), field_id)
        if reason:
            raise PlanDerivationError(reason)


def derive_entity_controls(values, prepared_geometry=None) -> EntityControls:
    """The embedded entities and per-entity constraints, checked before a
    run (Plan 41 GN9)."""
    from .entity_controls import (
        FIELD_ID, EntityRefusal, rows_from_text, validate)

    values = dict(values or {})
    try:
        rows = rows_from_text(values.get('rows'))
        _require_same_bodies(rows, prepared_geometry, FIELD_ID)
        return validate(rows)
    except EntityRefusal as error:
        raise PlanDerivationError(f'Gmsh entity controls: {error}') from None


def derive_structure(values, prepared_geometry=None) -> Structure:
    """The transfinite surfaces, volumes and automatic structuring, checked
    before a run (Plan 41 GN8)."""
    from .structure import (
        FIELD_ID, StructureRefusal, rows_from_text, validate)

    values = dict(values or {})
    try:
        rows = rows_from_text(values.get('rows'))
        _require_same_bodies(rows, prepared_geometry, FIELD_ID)
        return validate(rows)
    except StructureRefusal as error:
        raise PlanDerivationError(f'Gmsh structure: {error}') from None


def derive_native_fields(values, algorithms, size_fields=None,
                         prepared_geometry=None) -> NativeFields:
    """The size fields made from any Gmsh field type, checked before a run.

    Plan 41 GN6. The rows are validated against the field catalogue; an
    anisotropic type is refused while neither BAMG nor MMG3D is selected, and
    a metric cannot be combined with the sizes of the other size fields.
    """
    from .field_catalogue import (
        FIELD_ID, FieldRefusal, TYPES, rows_from_text, validate)

    values = dict(values or {})
    try:
        rows = rows_from_text(values.get('rows'))
        _require_same_bodies(rows, prepared_geometry, FIELD_ID)
        plan = validate(
            rows, surface_algorithm=getattr(algorithms, 'surface', ''),
            volume_algorithm=getattr(algorithms, 'volume', ''))
    except FieldRefusal as error:
        raise PlanDerivationError(f'Gmsh size fields: {error}') from None
    metric = [n.name for n in plan.nodes
              if n.enabled and n.background and TYPES[n.gmsh].anisotropic]
    if metric and size_fields is not None and size_fields.fields:
        raise PlanDerivationError(
            'Gmsh size fields: '
            + ', '.join(repr(n) for n in metric)
            + ' give a metric, which cannot share the background with the '
              'sizes of the other size fields and surface sizes; turn those '
              'off, or put everything in one anisotropic field')
    # DP-9317. A boundary layer is all a BoundaryLayer field is for, and one
    # that is not in the background grows none.
    idle = [n.name for n in plan.nodes
            if n.enabled and not n.background and n.gmsh == 'BoundaryLayer']
    if idle:
        plan = replace(plan, warnings=(*plan.warnings, (
            'boundary layer field ' + ', '.join(repr(n) for n in idle)
            + ' has Background off, so it grows no layer')))
    return plan


def derive_job_intent(request) -> JobIntent:
    """Derive the immutable job from an :class:`EnginePlanRequest`."""
    carrier = dict(request.intent.native or {})
    native = dict(carrier.get('gmsh') or {})
    return derive_from_native(
        native, bbox=getattr(request, 'bbox', None),
        # Plan 28's key rides along with the native section rather than being
        # read from a database here: the plan request is the only thing this
        # function is given, and element order depends on the target solver.
        target_solver=carrier.get('targetSolver') or 'unselected',
        size_preset=carrier.get('sizePreset'),
        metadata={
            'engine_id': 'gmsh',
            'configuration_revision': getattr(
                request, 'configuration_revision', None),
        },
        # Plan 33 DP-X2. The policy reached the plan document and stopped
        # there; the thread count the plan reports is now the one the job
        # carries, because both are derived from it here.
        resource_policy=dict(getattr(request, 'resource_policy', None) or {})
        or None,
        **dict(getattr(request, 'domain_sizes', None) or {}))


#: DP-8971. The most an automatic first layer takes of the model's shortest
#: side. Three layers at 1.2 are then a fifth of that side, two fifths of the
#: radius of a pipe. MEASURED at Coarse on a bent pipe 20 mm across and 0.7 m
#: from corner to corner: the layer of the mesh size alone made a stack of
#: 8.2 mm on a radius of 10 mm, and the cells squeezed in along the axis read
#: 84 degrees; 5.0 mm read 78 and 4.0 mm reads 64.
SLIM_SHARE = 0.055


def automatic_first_layer(size_preset, bbox, target_size=None, inside=True,
                          sides=None):
    """The first layer of a First height left on Auto, in metres.

    DP-7923. The one place that works it out: the run takes it from here, and
    so does every page that states it. ``None`` where neither the extent of
    the model nor a target size is known.

    DP-8971. The mesh size follows the longest extent of the model, so the
    layers of a long slim one filled it: they stay under ``SLIM_SHARE`` of its
    shortest side. ``inside`` is false for a body in an outer domain: they
    grow round it, and its shortest side says nothing of the room there.

    DP-8982. ``sides`` gives the axes along which walls with layers face each
    other (``layer_room.sides``), asked for only where the limit bites: the
    thickness of a drawn section is no room its layers need.
    """
    from foammesh.core.sizing import derive_sizes, diagonal_divisor

    # DP-7998. A stored target size is text: the page fell silent on it.
    target_size = float(target_size) if target_size else None
    bounds = _bounds_of(bbox)
    if bounds is None and not target_size:
        return None
    proposal = derive_sizes(
        size_preset,
        None if bounds is None else (
            bounds[0], bounds[3], bounds[1], bounds[4], bounds[2], bounds[5]),
        diagonal=(target_size * diagonal_divisor(size_preset)
                  if target_size else None),
        # DP-8032. The box outranks the length: the size itself is handed on.
        typed={'background_cell': target_size})
    if proposal is None:
        return None
    first = proposal.first_layer_height.value
    if not inside or bounds is None:
        return first
    extents = [high - low for low, high in zip(bounds[:3], bounds[3:])]
    # a flat face is as thick as the rounding of its corners
    counted = [axis for axis in range(3)
               if extents[axis] > 1e-6 * max(extents)]
    if sides is not None and counted \
            and first > SLIM_SHARE * min(extents[axis] for axis in counted):
        faced = sides()
        if faced is not None:
            counted = [axis for axis in counted if axis in faced]
    return min([first, *(SLIM_SHARE * extents[axis] for axis in counted)])


#: Cells along the inner body under which it is said to be coarse.
COARSE_BODY_CELLS = 20


def coarse_inner_body(prepared_geometry, target) -> str:
    """DP-9431. One file encloses the others (a far field given as its own
    surface), so an Auto size is measured on the far field. Said when that
    leaves the bodies inside with few cells; the size is not changed."""
    manifest = getattr(prepared_geometry, 'manifest', None) or {}
    boxes = []
    for record in manifest.get('sources') or ():
        try:
            x0, x1, y0, y1, z0, z1 = (float(v) for v in record['bbox'])
        except (KeyError, TypeError, ValueError):
            return ''
        boxes.append(((x0, y0, z0), (x1, y1, z1)))
    if len(boxes) < 2 or not target:
        return ''
    boxes.sort(key=lambda box: math.dist(*box), reverse=True)
    outer, inner = boxes[0], boxes[1:]
    low = [min(box[0][axis] for box in inner) for axis in range(3)]
    high = [max(box[1][axis] for box in inner) for axis in range(3)]
    if not (all(outer[0][a] <= low[a] and high[a] <= outer[1][a]
                for a in range(3))
            and math.dist(*outer) >= 3 * math.dist(low, high)):
        return ''
    cells = max(h - l for l, h in zip(low, high)) / float(target)
    if cells >= COARSE_BODY_CELLS:
        return ''
    return (f'the body inside the outer surface is coarse: the automatic '
            f'target size, {float(target):.3g} m, comes from the outer '
            f'surface and gives about {max(cells, 1):.0f} cells along the '
            'body; type a smaller target size or add a size on the body')


def derive_from_native(native: dict, *, bbox=None, metadata=None,
                       target_solver='unselected',
                       prepared_geometry=None,
                       resource_policy=None,
                       size_preset=None,
                       proposed_size=False,
                       field_gradation=None, bodies=None,
                       section_body=None, layer_sides=None) -> JobIntent:
    """Derive from the raw ``gmsh`` configuration section.

    Split out from :func:`derive_job_intent` so the derivation can be unit
    tested per control without constructing a whole plan request.

    ``target_solver`` is the Plan 28 key. It reaches the derivation rather than
    the runner because the element order it gates has to be settled while the
    user can still see the reason.

    Plan 33 W-G1. ``prepared_geometry`` is the revision the job is being
    written against. Per-surface size rows name a prepared boundary, and the
    Gmsh tag that boundary holds is a property of the revision, so it is
    resolved here rather than saved.

    DP-7715. ``proposed_size`` says the stored target size is the size
    field's and not a person's, and ``field_gradation`` is the gradation of
    that field (``None``: the field keeps its largest size). ``bodies`` and
    ``section_body`` are those of ``derive_global_sizing``. DP-8982:
    ``layer_sides`` is ``layer_room.sides`` of the case.
    """
    native = dict(native or {})
    dimensionality = derive_dimensionality(native.get('dimensionality'))
    from foammesh.core.sizing import curvature_points, diagonal_divisor

    # Plan 37 UF13. Containment is only asked of a volume route: the planar
    # route below drops the farfield outright.
    farfield = derive_farfield(
        native.get('farfield'),
        None if dimensionality.planar else bbox)
    outer = farfield if not dimensionality.planar and _bounds_of(
        bbox) is not None else Farfield()
    sizing = derive_global_sizing(
        native.get('globalSizing'), bbox, diagonal_divisor(size_preset),
        curvature_points(size_preset),
        check_memory=not outer.enabled and not dimensionality.planar,
        bodies=bodies,
        section_body=section_body if dimensionality.planar else None)
    if outer.enabled:
        sizing, farfield = _sized_for_domain(
            sizing, farfield, _bounds_of(bbox), proposed_size,
            field_gradation)
    if (sizing.sources.get('targetSize') == 'derived' and not outer.enabled
            and not dimensionality.planar):
        coarse = coarse_inner_body(prepared_geometry, sizing.target_size)
        if coarse:
            sizing = replace(sizing, warnings=(*sizing.warnings, coarse))
    structuring = derive_structuring(native.get('structuring'), target_solver)
    algorithms = derive_algorithms(
        native.get('algorithms'), target_solver,
        automatic_structuring=structuring.automatic)
    if dimensionality.planar and algorithms.cell_shape == 'hexahedral':
        # DP-8907. A section has no volume to cut into hexahedra: they are
        # its quadrangles, one cell thick. The subdivision for volumes left
        # the triangles as they were.
        algorithms = replace(
            algorithms, cell_shape='quadrangles', warnings=tuple(
                text for text in algorithms.warnings
                if text != HEXAHEDRAL_ON_CURVES))
    if dimensionality.planar and _bounds_of(bbox) is not None:
        refuse_section_memory(
            bbox, sizing, *algorithms.section_shape())
    parallel = derive_parallel(native.get('parallel'), algorithms,
                               resource_policy=resource_policy)
    healing = derive_healing(native.get('healing'))
    quality = derive_thresholds(native.get('optimization'))
    layers = derive_boundary_layers(
        native.get('boundaryLayers'), target_size=sizing.target_size,
        first_default=automatic_first_layer(
            size_preset, bbox, sizing.target_size,
            inside=not outer.enabled and not dimensionality.planar,
            sides=None if layer_sides is None else lambda: layer_sides(
                native.get('boundaryLayers'))))
    size_fields = derive_size_fields(_rows(native.get('sizeFields')), bbox)
    # Per-surface sizes are ordinary size fields once compiled, and they have
    # to join this plan rather than travel beside it: Gmsh keeps one background
    # field, so a second plan would mean a second background field replacing
    # the first.
    size_fields = size_fields.merged_with(derive_surface_sizes(
        _rows(native.get('surfaceSizes')), target_size=sizing.target_size,
        prepared_geometry=prepared_geometry,
        largest=(farfield.growth or sizing.section_growth).get('far')))
    # Plan 31 CP-08 item 1. The wiring is checked here, on the merged plan,
    # because that is what reaches Gmsh: a reference to a field the plan does
    # not carry, or two fields reading each other, is a refusal now rather
    # than a mesh nobody asked for.
    validate_field_graph(size_fields.fields)
    options = derive_option_overrides(native.get('options'))
    native_fields = derive_native_fields(
        native.get('nativeFields'), algorithms, size_fields,
        prepared_geometry=prepared_geometry)
    point_sizes = derive_point_sizes(native.get('pointSizes'))
    entity_controls = derive_entity_controls(
        native.get('entityControls'), prepared_geometry)
    structure = derive_structure(native.get('structure'), prepared_geometry)
    export = derive_export(native.get('output'), target_solver)
    curves = derive_curve_controls(_rows(native.get('curveControls')))
    volumes = derive_volume_controls(_rows(native.get('volumeControls')))
    periodic = derive_periodic_pairs(_rows(native.get('periodicPairs')))
    over, said = sizes_over_the_target(
        size_fields, curves, volumes, sizing,
        farfield.growth or sizing.section_growth, options)
    if over:
        # One that cannot be used coarsens nothing.
        size_fields = replace(size_fields, warnings=(*(
            text for text in size_fields.warnings
            if not (text.endswith('coarsen rather than refine') and any(
                text.startswith(f'size field {name!r} ') for name in over))),
            said))
    conflicts = farfield_role_conflicts(
        _rows(native.get('volumeControls')), farfield)
    if conflicts and not dimensionality.planar:
        raise PlanDerivationError('; '.join(conflicts))

    if dimensionality.planar:
        # FC-E. Two controls in this job are about a volume Gmsh will not
        # mesh on this route, and a job that carried them anyway would reach
        # the runner asking for a boundary layer on a model with no volumes.
        # Cleared here, where the reason can still be read, rather than
        # silently ignored there. The expected volume families are left as
        # they are: they say what the cell shape owes, and the runner reads
        # the dimensionality when it decides whether that debt is owed.
        if layers.enabled:
            layers = derive_boundary_layers(None,
                                            target_size=sizing.target_size)
            dimensionality = replace(dimensionality, warnings=(
                *dimensionality.warnings,
                'boundary layers are not grown on a two-dimensional section: '
                'Gmsh extrudes a layer off a surface into a volume, and this '
                'route meshes the surface itself. The layer request was '
                'dropped.'))
        if farfield.enabled:
            farfield = Farfield()
            dimensionality = replace(dimensionality, warnings=(
                *dimensionality.warnings,
                f'the farfield {farfield.shape} is a solid cut against '
                'imported solids, so it cannot be built for a '
                'two-dimensional section. The farfield request was '
                'dropped.'))
        # DP-8940. The run grows cells from the holes as from the bodies.
        farfield = replace(farfield, growth=dict(sizing.section_growth))

    if solver_token(target_solver) == 'openfoam' and any(
            op.kind == 'embed' and op.dim == 2 and op.enabled
            for op in entity_controls.ops):
        # DP-9316. The mesh conforms to the sheet, and the polyMesh has no
        # patch, faceZone or baffle for it.
        entity_controls = replace(entity_controls, warnings=(
            *entity_controls.warnings,
            'an embedded surface is not carried into the OpenFOAM mesh'))

    warnings = (
        *sizing.warnings, *healing.warnings, *layers.warnings,
        *size_fields.warnings, *periodic.warnings, *export.warnings,
        *algorithms.warnings, *dimensionality.warnings,
        *curve_size_warnings(curves, sizing), *options.warnings,
        *native_fields.warnings, *point_sizes.warnings,
        *entity_controls.warnings, *structure.warnings,
        *size_fields_outside(native, bbox, farfield),
    )
    if (parallel.requested_volume_threads > 1 and not parallel.volume_threaded
            and not dimensionality.planar):      # DP-9009: a section has none
        # Silence here reads as "sixteen threads were used". They were not.
        warnings = (*warnings, (
            f'the {algorithms.volume} volume algorithm is single-threaded, so '
            f'the requested {parallel.requested_volume_threads} threads apply '
            f'to surface meshing only; choose hxt for a threaded volume pass'))
    return JobIntent(
        schema_version=JOB_SCHEMA_VERSION, sizing=sizing, algorithms=algorithms,
        parallel=parallel, healing=healing, quality=quality, layers=layers,
        size_fields=size_fields, curve_controls=curves, volume_controls=volumes,
        periodic=periodic, dimensionality=dimensionality,
        farfield=farfield, structuring=structuring,
        export=export, warnings=warnings, options=options,
        native_fields=native_fields, point_sizes=point_sizes,
        entity_controls=entity_controls, structure=structure,
        msh_write=_msh_write_choice(native.get('options')),
        unit_pins=_unit_pin_request(native.get('options')),
        mesh_actions=derive_mesh_actions(native.get('meshActions')),
        metadata=dict(metadata or {}))
