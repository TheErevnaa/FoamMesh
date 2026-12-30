#!/usr/bin/env python
# -*- coding: utf-8 -*-


from enum import Enum, auto, IntEnum

from foammesh.support.simple_db.simple_schema import FloatType, IdReference, IntKeyList, EnumType, IntType, TextType, BoolType, VectorComposite
from foammesh.support.simple_db.simple_schema import ErrorType, ValidationError


CURRENT_CONFIGURATIONS_VERSION = 14
CONFIGURATIONS_VERSION_KEY = 'version'
#: DP-7411. FoamMesh's own note, as the version is: no field shows it.
DEFAULT_LAYER_PATTERN_KEY = 'defaultLayerPattern'
#: DP-8118. The same for the default refinement group.
DEFAULT_WALLS_GROUP_KEY = 'defaultWallsGroup'


class Step(IntEnum):
    NONE = -1

    GEOMETRY = 0
    GEOMETRY_REPAIR = auto()
    REGION = auto()
    BASE_GRID = auto()
    CASTELLATION = auto()
    SNAP = auto()
    BOUNDARY_LAYER = auto()
    EXPORT = auto()

    LAST_STEP = EXPORT


class MeshEngine(Enum):
    """Persisted meshing-method choice.

    New projects remain unselected until the user explicitly chooses an
    engine.
    """

    UNSELECTED = 'unselected'
    SNAPPY = 'snappy'
    GMSH = 'gmsh'


class TargetSolver(Enum):
    """The solver this mesh is being built for.

    Plan 28. The choice is not cosmetic: SU2 reads tetrahedra, hexahedra,
    prisms and pyramids and nothing else, so an engine that emits polyhedral
    cells cannot serve it. Which engines are offered, which quality check runs
    and which export format is the default all follow from this one key.

    Existing projects predate the key and read UNSELECTED, which keeps the
    permissive pre-Plan-28 behaviour: everything is offered, nothing is
    refused.
    """

    UNSELECTED = 'unselected'
    OPENFOAM = 'openfoam'
    SU2 = 'su2'


class ExecutionMode(Enum):
    AUTO = 'auto'
    SERIAL = 'serial'
    PARALLEL = 'parallel'


class BoundaryCategory(Enum):
    """Engine-neutral boundary classification carried by prepared geometry.

    Authored before a mesher is chosen and consumed by every engine's
    publication step to give published patches real OpenFOAM types.
    """

    WALL = 'wall'
    INLET = 'inlet'
    OUTLET = 'outlet'
    SYMMETRY = 'symmetry'
    # Plan 30 WP12. An axisymmetric wedge: the two planes of a one-cell-thick
    # sector. OpenFOAM has a distinct patch type for it -- `wedge` applies the
    # axisymmetric transform, `symmetryPlane` does not -- and without this the
    # only reachable answer published a wedge case as two symmetry planes,
    # which solves a different problem quietly.
    WEDGE = 'wedge'
    FAR_FIELD = 'far_field'
    INTERFACE = 'interface'
    UNCLASSIFIED = 'unclassified'


class InterfaceCoupling(Enum):
    """Engine-neutral geometry connector authored before mesher selection."""

    CONFORMAL = 'conformal'
    CYCLIC = 'cyclic'
    NON_CONFORMAL = 'non_conformal'


class PairForm(Enum):
    """DP-6678. How the two sides of a pair meet.

    ``conformal``: face to face, one mesh on both sides (an OpenFOAM
    ``cyclic`` pair). ``nonConformal``: two meshes that do not match, joined
    when the case is exported (``nonConformalCyclic``). A pair row holds it
    in ``form``; a row that holds none has the form its meshing method makes
    by itself (Gmsh conformal, snappyHexMesh non-conformal). Not tied to
    periodic pairs: a pair of another kind stores the same two words.
    """

    CONFORMAL = 'conformal'
    NON_CONFORMAL = 'nonConformal'


class InterfaceTransform(Enum):
    COINCIDENT = 'coincident'
    TRANSLATIONAL = 'translational'
    ROTATIONAL = 'rotational'


class GmshSurfaceAlgorithm(Enum):
    """Gmsh ``Mesh.Algorithm`` values, by name rather than magic number.

    Plan 31 FC-B. The last two are the quad surfacers.  MEASURED on the
    catalogue rather than assumed -- see
    ``plans/evidence/plan31/fcb-algorithms/surface.json`` for the element
    families each one wrote.

    Plan 41 GN2 (DP-1388). All nine of Gmsh's 2D algorithms are offered, and
    none is swapped for another because of the target solver: a quad surface
    is the Gmsh route's to make, and the OpenFOAM publisher declines it at
    export, with the reason.
    """

    MESHADAPT = 'meshadapt'
    AUTOMATIC = 'automatic'
    DELAUNAY = 'delaunay'
    FRONTAL_DELAUNAY = 'frontal_delaunay'
    PACKING_PARALLELOGRAMS = 'packing_parallelograms'
    #: ``Mesh.Algorithm`` 8. Triangles laid out for recombination.
    FRONTAL_DELAUNAY_QUADS = 'frontal_delaunay_quads'
    #: ``Mesh.Algorithm`` 11. Writes quadrilaterals on its own.
    QUASI_STRUCTURED_QUAD = 'quasi_structured_quad'
    #: ``Mesh.Algorithm`` 3. Plan 41 GN2: meshes the boundary only, from the
    #: discrete entity's own initial mesh.
    INITIAL_MESH_ONLY = 'initial_mesh_only'
    #: ``Mesh.Algorithm`` 7. Plan 41 GN2: the anisotropic 2D mesher.
    BAMG = 'bamg'


class GmshVolumeAlgorithm(Enum):
    """Gmsh ``Mesh.Algorithm3D`` values.

    Measured over the fifteen-geometry catalogue: Delaunay reaches a median
    maximum non-orthogonality of 50.1 against HXT's 51.9, and HXT is roughly
    twice as fast and is the threaded one. Quality is the gate, so Delaunay is
    the default and HXT is offered for speed.

    Plan 31 FC-B added MMG3D on the same gate, and only because it won on it.
    Run across the whole catalogue twice -- once at the common target size,
    then again with Delaunay and HXT re-run at the length scale that gives
    them MMG3D's cell count, because the first sweep bought MMG3D's angles
    with roughly twice the cells -- it came out ahead at equal size on every
    geometry that meshed: median maximum non-orthogonality 45.0 against
    Delaunay's 49.2 and HXT's 50.3, median maximum skewness 0.484 against
    0.586 and 0.595, and the worst case in the catalogue 59.4 against 70.6.
    It is not the default, for two measured reasons: it is roughly twice
    Delaunay's wall clock and three times HXT's, and it does not always
    deliver -- of the sixteen it failed outright on ``annulus_shell``
    ("Mmg3d: unable to set mesh size") and on ``box_with_cavity`` produced a
    mesh the polyMesh publisher rejects as non-manifold. The tables are in
    ``plans/evidence/plan31/fcb-algorithms/``.
    """

    DELAUNAY = 'delaunay'
    FRONTAL = 'frontal'
    HXT = 'hxt'
    #: ``Mesh.Algorithm3D`` 7. Best angles measured, at twice the wall clock,
    #: and it refuses some geometry the other two mesh.
    MMG3D = 'mmg3d'
    #: ``Mesh.Algorithm3D`` 3. Plan 41 GN2 (DP-1388): the initial mesh only.
    INITIAL_MESH_ONLY = 'initial_mesh_only'
    #: ``Mesh.Algorithm3D`` 9. Plan 41 GN2 (DP-1388): the R-tree mesher.
    RTREE = 'rtree'


class GmshSealedCavityPolicy(Enum):
    """What to do with a volume the farfield cut leaves inside the geometry.

    Plan 31 CP-08 item 7. A cut against a solid with internal voids leaves
    the external domain and one volume per void. MEASURED on the six
    assembly fixtures at padding 1.5: every one leaves at least one, and the
    drone quadcopter leaves five. Discarding them is right for external
    flow -- the solver would otherwise be handed a region no inlet reaches --
    and wrong for a case about the internal passages, so which it is has to
    be asked rather than assumed.
    """

    #: Mesh the external domain alone. The pockets are named in a warning.
    DISCARD = 'discard'
    #: Mesh the pockets too, as regions disconnected from the domain.
    KEEP = 'keep'
    #: Stop, and say what was found, so the geometry can be looked at.
    REFUSE = 'refuse'


class FarfieldShape(Enum):
    """The closed primitive a farfield is (Plan 37 UF13, section 4.4).

    One authored specification, consumed by every engine adapter
    (``core/mesh/farfield_spec.py``). ``box`` is the padded box every project
    held before UF13, so it is the default an older document migrates to.
    """
    BOX = 'box'
    SPHERE = 'sphere'
    CYLINDER = 'cylinder'


class FarfieldCentreMode(Enum):
    """Where a farfield is centred: on the model, or where the user says."""
    #: The centre of the imported model's bounding box, re-read every run.
    AUTO = 'auto'
    #: The ``centre`` vector, in metres.
    EXPLICIT = 'explicit'


class OuterSideType(Enum):
    """What one side of a box outer domain is (DP-9111)."""
    FAR_FIELD = 'far_field'
    INLET = 'inlet'
    OUTLET = 'outlet'
    WALL = 'wall'
    SYMMETRY = 'symmetry'
    PATCH = 'patch'


class GmshRenumberMethod(Enum):
    """The node renumbering methods Gmsh 4.15.2 offers.

    ``gmsh.model.mesh.computeRenumbering(method)`` documents exactly three:
    "RCMK" (reverse Cuthill-McKee), "Hilbert" (along a Hilbert curve) and
    "Metis". DP-1471: Generate's Renumber action offered all three while the
    export-time renumber ran RCMK only; both now read this one list.
    """

    RCMK = 'rcmk'
    HILBERT = 'hilbert'
    METIS = 'metis'


class GmshRecombinationAlgorithm(Enum):
    """How Gmsh turns the surface triangles into quadrangles.

    ``Mesh.RecombinationAlgorithm``, and the four here are the four that were
    MEASURED to produce a mesh. On duct.step at a 0.04 m target with
    ``Mesh.RecombineAll`` on: simple (0) gave 306 quadrangles and 70 leftover
    triangles; blossom (1) gave 356 quadrangles and no triangles; simple
    full-quad (2) gave 460; blossom full-quad (3) gave 408. Four values, four
    different meshes -- so the choice is real, and blossom is the default
    because it is the one that left no triangles behind. It is also the value
    the runner hard-coded before this control existed.

    Values outside the four are not offered because the option accepts them
    and the mesh does not survive: 4 read back as 4 and then ``generate(3)``
    produced **no elements at all**, surface and volume both empty, without
    raising; 9 was clamped back to 0 in silence. Reading the option back is
    not evidence that a mesh exists.

    Note what the volume was in every one of those runs: pyramids and
    tetrahedra, never hexahedra. Recombination gives a quadrangle *surface*
    mesh, and the pyramids are how Gmsh closes those quads onto a tetrahedral
    interior. That is the mesh SU2 reads. It is not a hex mesh, and
    :class:`GmshCellShape` is where hexahedra come from.
    """

    SIMPLE = 'simple'
    BLOSSOM = 'blossom'
    SIMPLE_FULL_QUAD = 'simple_full_quad'
    BLOSSOM_FULL_QUAD = 'blossom_full_quad'
    BIPARTITE_LABELLING = 'bipartite_labelling'


class GmshCellShape(Enum):
    """What the volume mesh is made of.

    ``hexahedral`` subdivides the tetrahedral mesh into hexahedra
    (``Mesh.SubdivisionAlgorithm``). Measured on four geometries: all pass
    checkMesh, at roughly four times the cell count and higher
    non-orthogonality than tetrahedra.

    DP-628 (field audit 0924 gmsh-generate-export D5). That is not a promise
    on curved geometry. MEASURED (Gmsh 4.15.2, a box with a spherical hole,
    target 0.2 mm, minimum 0.05 mm): 5500 hexahedra, one of them inverted at
    SICN -0.256. checkMesh called that mesh OK; the product's quality gate
    refuses it as invalid, and that cannot be waived. At 0.12 mm the worst
    SICN was 0.307 and it passed. The derivation says so when hexahedra are
    asked for.

    Gmsh's surface recombination (``Mesh.RecombineAll``) is a setting of its
    own (``recombine``). It gives tetrahedra and pyramids; DP-7675: OpenFOAM
    takes them on a box or a cylinder, and the mesh is judged once made.

    Plan 31 CP-08 item 3 measured Gmsh's other two subdivisions on duct.step:
    ``Mesh.SubdivisionAlgorithm`` 1 ("all quadrangles") left the mesh as it
    found it there, and 3 (barycentric) split every tetrahedron into four.
    Plan 48 D4 (user, 2026-10-21) opens the whole Gmsh range: ``quadrangles``
    and ``barycentric`` are offered, each value read back live on Gmsh 4.15.2
    (``plans/evidence/plan48/fragments/gm2/live-enums.json``), and the run
    ledger records what Gmsh applied.
    """

    TETRAHEDRAL = 'tetrahedral'
    QUADRANGLES = 'quadrangles'
    HEXAHEDRAL = 'hexahedral'
    BARYCENTRIC = 'barycentric'


class DecompositionOrder(Enum):
    """The axis order ``hierarchicalCoeffs`` accepts (DP-594).

    A free-text box took ``abc`` and generation then failed with "unknown
    decomposition order"; these are the six orders
    ``openfoam/decomposition.ORDERS`` writes.
    """

    XYZ = 'xyz'
    XZY = 'xzy'
    YXZ = 'yxz'
    YZX = 'yzx'
    ZXY = 'zxy'
    ZYX = 'zyx'


class DecompositionCellsType(TextType):
    """Three whole numbers of at least 1, or empty to split evenly (DP-594).

    Refused at entry, with the field named, rather than at generation, where
    ``2 2`` or ``audit_x`` used to fail with "need three values".
    """

    CLAUSE = ('must be three whole numbers of at least 1, one per axis '
              '(for example 2 2 1 or (2 2 1)), or empty to split the ranks '
              'evenly')

    @classmethod
    def usable(cls, text) -> bool:
        from foammesh.openfoam.decomposition import cell_values
        values = cell_values(text)
        if not values:
            return True
        if len(values) != 3:
            return False
        try:
            return all(int(item) >= 1 for item in values)
        except ValueError:
            return False

    def validate(self, value, name=None):
        validated = super().validate(value, name)
        if not self.usable(validated):
            raise ValidationError(ErrorType.RangeError, self.CLAUSE, name)
        return validated


class DecompositionMethod(Enum):
    """How ``decomposePar`` splits the mesh across ranks.

    Plan 26 WP9.2 exposed three of the nine ``decomposeParDict`` accepts.
    ``scotch`` is the shipped default and needs no coefficients;
    ``hierarchical`` and ``simple`` are offered because they are the ones a
    user can *steer* -- aligning the cuts with the geometry is the direct
    remedy for a decomposition-sensitive refinement.

    Plan 31 CP-07 item 4 adds the two that were withheld for the right reason
    stated the wrong way round. ``metis`` and ``kahip`` really are absent from
    some OpenFOAM builds, but omitting them everywhere meant a user with a
    build that *has* them could not reach them, and a user without them was
    told nothing. They are now declared here and answered against the selected
    runtime: present and loadable, the page offers them; missing, or shipped
    only as OpenFOAM's ``lib/dummy`` stub, the page shows the row disabled
    with the reason. The remaining four stay out because this product cannot
    write a complete dictionary for them at all -- ``manual`` needs a per-cell
    file, ``structured`` a patch list, ``multiLevel`` a per-level dictionary,
    and ``none`` is what running serially already does. See
    :data:`foammesh.openfoam.decomposition.REGISTRY`, which is where all nine
    are declared once.
    """

    SCOTCH = 'scotch'
    HIERARCHICAL = 'hierarchical'
    SIMPLE = 'simple'
    METIS = 'metis'
    KAHIP = 'kahip'
    #: Plan 50 IP17 (DP-6304). Offered only when the runtime reports
    #: ``libptscotchDecomp.so``; never the default.
    PTSCOTCH = 'ptscotch'


class GmshQualityMeasure(Enum):
    """Gmsh ``Mesh.QualityType``."""

    SICN = 'sicn'
    SIGE = 'sige'
    GAMMA = 'gamma'
    DISTO = 'disto'


class GmshSizeFieldType(Enum):
    #: Plan 58. The standard size patterns: a formula in x, y and z that
    #: `core/gmsh/size_patterns.py` writes from the numbers of the row. First
    #: in the list, the formula typed by hand last of the ways to say a size.
    AROUND_BODY = 'around_body'
    BODY_WAKE = 'body_wake'
    AXIS_BAND = 'axis_band'
    NEAR_PLANE = 'near_plane'
    AROUND_POINT = 'around_point'
    AROUND_LINE = 'around_line'
    AXIS_RAMP = 'axis_ramp'
    DISTANCE_THRESHOLD = 'distance_threshold'
    BOX = 'box'
    BALL = 'ball'
    CYLINDER = 'cylinder'
    FRUSTUM = 'frustum'
    #: An arbitrary expression in x, y and z. The most expressive refinement
    #: Gmsh offers, and the easiest to misuse: a mistyped exponent asks for a
    #: mesh nobody wants, so the expression is validated and costed first.
    MATH_EVAL = 'math_eval'
    #: Plan 30 WP12. A size held inside the entities the scope names and
    #: nowhere else. Gmsh's `Restrict` wraps another field and clips it to a
    #: list of surfaces or volumes; the row supplies a constant inside size,
    #: which is what makes it a local override rather than a ramp.
    RESTRICT = 'restrict'
    #: Plan 30 WP12. Curvature of the distance to the scoped surfaces, mapped
    #: to a size. `Mesh.MeshSizeFromCurvature` does this globally; this does
    #: it for one face group, with its own range.
    CURVATURE = 'curvature'


class GmshSizeExtension(Enum):
    """``Mesh.MeshSizeExtendFromBoundary``: where the sizes on the boundary
    spread inwards. Plan 48 D4 (DP-2952): Gmsh's whole set, {0, 1, 2, -2, -3};
    the codes are ``foammesh.core.gmsh.sizing.EXTEND_FROM_BOUNDARY``. It was
    an on/off box (1 or 0), and a project saved then loads as 1 or 0
    (:class:`CodedEnumType`)."""

    NEVER = 'never'
    SURFACES_AND_VOLUMES = 'surfaces_and_volumes'
    SURFACES_AND_VOLUMES_SMALLEST_EDGE = 'surfaces_and_volumes_smallest_edge'
    SURFACES_ONLY = 'surfaces_only'
    VOLUMES_ONLY = 'volumes_only'


class GmshImportLabels(Enum):
    """``Geometry.OCCImportLabels``: whether STEP names and colours are read.
    Plan 48 D4 (DP-2952): Gmsh's whole set, {0, 1, 2}; 2 also applies Gmsh's
    slow fix for parts whose stored location is wrong. Codes are
    ``foammesh.core.gmsh.topology.IMPORT_LABELS``. It was an on/off box."""

    OFF = 'off'
    ON = 'on'
    ON_WITH_LOCATION_FIX = 'on_with_location_fix'


#: The Gmsh number each choice stands for (Plan 48 DP-2952).
GMSH_SIZE_EXTENSION_CODES = {
    GmshSizeExtension.NEVER.value: 0,
    GmshSizeExtension.SURFACES_AND_VOLUMES.value: 1,
    GmshSizeExtension.SURFACES_AND_VOLUMES_SMALLEST_EDGE.value: 2,
    GmshSizeExtension.SURFACES_ONLY.value: -2,
    GmshSizeExtension.VOLUMES_ONLY.value: -3,
}
GMSH_IMPORT_LABEL_CODES = {
    GmshImportLabels.OFF.value: 0,
    GmshImportLabels.ON.value: 1,
    GmshImportLabels.ON_WITH_LOCATION_FIX.value: 2,
}


def gmshJobCode(code: int):
    """A coded choice as the job writes it (Plan 48 DP-2952): 0 and 1 stay
    the booleans the job held before the choice, so an untouched project's
    job -- whose digest keys the mesh cache -- is byte for byte the same;
    any other code is its number. The runner reads both."""
    return bool(code) if code in (0, 1) else int(code)


def gmshCode(value, codes: dict, default: int) -> int:
    """The Gmsh number a stored choice stands for (Plan 48 DP-2952).

    Takes the choice (``'surfaces_only'`` or its enum member), a Gmsh code
    (``-2``, ``'-2'``), or the ``True`` / ``False`` an older project or job
    holds (1 / 0). Anything else is refused with the choices named.
    """
    if value is None:
        return int(default)
    if isinstance(value, bool):
        return int(value)
    value = getattr(value, 'value', value)
    text = str(value).strip()
    key = text.split('.')[-1].lower()
    if key in codes:
        return int(codes[key])
    try:
        number = int(text)
    except ValueError:
        number = None
    if number is not None and number in codes.values():
        return number
    raise ValueError(
        f'{value!r} is not one of ' + ', '.join(
            f'{name} ({code})' for name, code in codes.items()))


class CodedEnumType(EnumType):
    """A choice that stands for a Gmsh number and used to be an on/off box.

    Plan 48 DP-2952. A project saved with the box holds ``True`` / ``False``;
    those load as the choices whose codes are 1 and 0, so the project meshes
    as it did. A Gmsh code (``-2``, ``'2'``) is accepted too and stored as its
    choice, so the local API can give the number Gmsh documents.
    """

    def __init__(self, enumClass, codes: dict):
        self._codes = dict(codes)
        super().__init__(enumClass)

    def validate(self, value, name=None):
        if isinstance(value, bool):
            value = int(value)
        if not isinstance(value, Enum):
            try:
                number = int(str(value).strip())
            except (TypeError, ValueError):
                number = None
            if number is not None:
                for choice, code in self._codes.items():
                    if code == number:
                        value = choice
                        break
        return super().validate(value, name)


class GmshFieldCombiner(Enum):
    """How the size fields are folded into one background field."""

    MIN = 'min'
    MAX = 'max'


class GmshMeshDimension(Enum):
    """How many dimensions the case is meshed in.

    FC-E. Gmsh meshes a planar section with ``generate(2)`` and OpenFOAM has
    no two-dimensional mesh format, so the two other values here are not
    "mesh in 2D" -- they are "mesh the section, then extrude it into the one
    cell of thickness OpenFOAM reads as two-dimensional".

    ``two_d`` translates the section along the coordinate direction it is flat
    in and types the two new faces ``empty``. ``axisymmetric`` revolves it
    about an in-plane coordinate axis, half the angle each way, and types them
    ``wedge``; the halving is not cosmetic, it is what puts the centre plane
    on a coordinate plane, which ``wedgePolyPatch`` requires.
    """

    THREE_D = 'three_d'
    TWO_D = 'two_d'
    AXISYMMETRIC = 'axisymmetric'


class GmshWedgeAxis(Enum):
    """The coordinate axis an axisymmetric section is revolved about."""

    X = 'x'
    Y = 'y'
    Z = 'z'


class GmshCurveMode(Enum):
    NONE = 'none'
    TRANSFINITE = 'transfinite'
    SIZE = 'size'


class GmshTransfiniteLaw(Enum):
    PROGRESSION = 'progression'
    BUMP = 'bump'
    BETA = 'beta'


class GmshSurfaceArrangement(Enum):
    """How a transfinite surface's triangles lie when it is not recombined
    (Gmsh's ``setTransfiniteSurface`` arrangement)."""

    LEFT = 'left'
    RIGHT = 'right'
    ALTERNATE_LEFT = 'alternateleft'
    ALTERNATE_RIGHT = 'alternateright'


class GmshLayerMode(Enum):
    """How the boundary-layer stack is specified."""

    NONE = 'none'
    FIRST_AND_RATIO = 'first_and_ratio'
    TOTAL_AND_COUNT = 'total_and_count'


class GmshLayerPatchMode(Enum):
    """Which surfaces a boundary layer grows on.

    Plan 33 section 1.1. There used to be no such control: an empty list of
    patches meant every boundary surface, so a case that named nothing grew
    prisms across its inlet and outlet planes and nothing on screen said so.
    """

    SELECTED = 'selected'
    ALL_ELIGIBLE_WALLS = 'all_eligible_walls'


class GmshPeriodicTransform(Enum):
    TRANSLATION = 'translation'
    ROTATION = 'rotation'
    # Plan 41 GN11 (M-33): any invertible 3x3 plus a translation.
    AFFINE = 'affine'


class GeometryPreparationDecision(Enum):
    UNDECIDED = 'undecided'
    AS_IS = 'as_is'
    REPAIRED = 'repaired'
    WRAPPED = 'wrapped'
    OVERRIDDEN = 'overridden'


class BaseGridSizingMode(Enum):
    COUNTS = 'counts'
    TARGET_SIZE = 'target_size'


class MeshSizePreset(Enum):
    """Plan 40 UXA1: one choice that sizes both engines (core/sizing)."""
    COARSE = 'coarse'
    MEDIUM = 'medium'
    FINE = 'fine'
    CUSTOM = 'custom'


class PhysicsPreset(Enum):
    """Plan 54 R1 (R0 decision 2): the physics preset chosen for the case.

    The keys of ``core.presets.PRESETS`` and ``none``. Storing the choice
    writes nothing else: Apply preset fills the untouched fields, and so does
    the making of a project with a preset chosen (DP-7645).
    """
    NONE = 'none'
    INTERNAL_FLOW = 'internal_flow'
    EXTERNAL_AERO = 'external_aero'
    HEAT_EXCHANGER = 'heat_exchanger'
    ROTATING_ZONE = 'rotating_zone'


class GradingFine(Enum):
    """Plan 37 UF12: which side of one direction the small cells go on.

    blockMesh states a grading as last cell over first, so ``4`` puts the
    small cells at the *start* of the direction -- MEASURED on OpenFOAM 13
    (first width 0.0565, last 0.226 on a unit edge of eight cells). The ratio
    is always the largest cell over the smallest and this names the side, so
    nobody has to type a reciprocal to move the small cells.
    """
    START = 'start'
    END = 'end'
    CENTRE = 'centre'
    BOTH_EDGES = 'both_edges'


class BlockGradingFine(Enum):
    """`GradingFine` for an authored block, plus the typed segment text."""
    START = 'start'
    END = 'end'
    CENTRE = 'centre'
    BOTH_EDGES = 'both_edges'
    CUSTOM_PROFILE = 'custom_profile'


class RefinementRegionMode(Enum):
    """The ``mode`` of one ``refinementRegions`` entry in Foundation 13.

    Read off ``refinementRegions.C``: ``refineModeNames_`` is exactly
    ``(inside outside distance insideSpan outsideSpan)``, and each mode reads a
    different level spelling.  ``inside``/``outside`` read a plain
    ``level <label>``; ``distance`` reads ``levels ((dist lvl) ...)`` in order
    of increasing distance and non-increasing level; ``insideSpan`` and
    ``outsideSpan`` read a *single* ``level (dist lvl)`` pair plus
    ``cellsAcrossSpan``, and require a closeness point field the mesher opens
    ``MUST_READ``.
    """
    INSIDE = 'inside'
    OUTSIDE = 'outside'
    DISTANCE = 'distance'
    #: Refine where the surface's *internal* span is thinner than the span the
    #: requested cell count needs. Foundation 13 only accepts this on a
    #: ``triSurface`` geometry entry (``refinementRegions.C:566-616``).
    INSIDE_SPAN = 'insideSpan'
    #: The same, measured across the *external* gap between two surfaces.
    OUTSIDE_SPAN = 'outsideSpan'

    @property
    def isSpan(self) -> bool:
        return self in (RefinementRegionMode.INSIDE_SPAN,
                        RefinementRegionMode.OUTSIDE_SPAN)


class GeometryType(Enum):
    SURFACE = 'surface'
    VOLUME = 'volume'


class Shape(Enum):
    TRI_SURFACE_MESH = 'triSurfaceMesh'
    HEX = 'hex'
    CYLINDER = 'cylinder'
    SPHERE = 'sphere'
    HEX6 = 'hex6'
    # Plan 31. The three open (non-closed) searchable surfaces OpenFOAM 13
    # offers. Their values are the v13 run-time selection names exactly, so
    # the writer emits the member value and nothing has to translate.
    # MEASURED on OpenFOAM 13:
    #   plane -- plane_searchableSurface.H, keys planeType/point/normal,
    #            read through Foam::plane(dict) at plane.C:123-146.
    #   disk  -- disk_searchableSurface.C:179-181, keys origin/normal/radius.
    #   plate -- plate_searchableSurface.C:257-258, keys origin/span, span
    #            requiring exactly one zero component (the plate normal).
    # None of the three answers inside/outside queries -- they have no
    # hasVolumeType() override, so the base searchableSurface false stands --
    # which is why the writer routes them to refinementSurfaces and never to
    # refinementRegions (refinementRegions.C:59,117 warns and drops a shell
    # whose surface has no volume type).
    PLANE = 'plane'
    DISK = 'disk'
    PLATE = 'plate'
    X_MIN = 'xMin'
    X_MAX = 'xMax'
    Y_MIN = 'yMin'
    Y_MAX = 'yMax'
    Z_MIN = 'zMin'
    Z_MAX = 'zMax'

    PLATES = [X_MIN, X_MAX, Y_MIN, Y_MAX, Z_MIN, Z_MAX]

    #: The primitives written as a plain, open searchable surface. They can be
    #: refined against and snapped to, but they enclose nothing.
    OPEN_PRIMITIVES = [PLANE, DISK, PLATE]


class TriSurfaceDeclaration(Enum):
    """Which searchable-surface class a staged tri-surface is written as.

    ``AS_IMPORTED`` writes ``type triSurface``, which is what every case has
    always written. OpenFOAM 13 then works out for itself whether the surface
    can answer inside/outside queries, by counting open edges
    (``triSurface_searchableSurface.C:637-651``).

    ``ASSUME_CLOSED`` writes ``type closedTriSurface``. Its *only* difference
    from ``triSurface`` is that ``hasVolumeType()`` returns true
    unconditionally (``closedTriSurface.H:112-115``); v13 describes the class
    as being for a surface "meant to be closed but contains some
    imperfections, e.g. small holes or multiple parts". That one bit decides
    whether a ``mode inside``/``outside`` refinement region does anything
    (``refinementRegions.C:59,117`` warns and drops the shell otherwise) and
    whether ``zoneInside`` can name a cellZone (``surfaceZonesInfo.C:96``).
    So this is the user asserting closedness on a surface with pinholes,
    rather than watching those two features silently do nothing.
    """
    AS_IMPORTED = 'asImported'
    ASSUME_CLOSED = 'assumeClosed'


class SurfaceRole(Enum):
    """Plan 49 SR1. What a surface is, topologically (plan section 3).

    One of five, chosen once per surface. It is not the purpose (inlet,
    wall), which is ``boundaryCategory``, and not a mesh patch type, which is
    ``meshPatchType`` for an external boundary and is generated from a
    relation for everything coupled. ``foammesh.db.surface_intent`` keeps the
    model's rules.
    """
    #: A surface bounding one region: a named patch of a free type.
    EXTERNAL_BOUNDARY = 'externalBoundary'
    #: Identifiable faces inside one region: a face zone, no patch.
    INTERNAL_FACE = 'internalFace'
    #: Two regions sharing one face topology; region split pairs the sides.
    REGION_INTERFACE_CONFORMAL = 'regionInterfaceConformal'
    #: Two regions meshed separately and coupled non-conformally.
    REGION_INTERFACE_NON_CONFORMAL = 'regionInterfaceNonConformal'
    #: An impermeable thin wall inside one region: two same-region walls.
    BLOCKING_BAFFLE = 'blockingBaffle'
    #: DP-6678 (R19). Faces inside one region the flow passes with a pressure
    #: jump (a fan, a porous sheet): meshed as an internal face, exported as
    #: a coupled pair of patches.
    JUMP_SURFACE = 'jumpSurface'


class JumpKind(Enum):
    """DP-6678 (R19). What a jump surface stands for.

    The kind only: FoamMesh holds no pressure rise, fan curve or loss
    coefficient. The solver set-up reads the kind from the hand-off and
    asks for those.
    """
    FAN = 'fan'
    POROUS = 'porous'


class MeshPatchType(Enum):
    """Plan 49 SR1. The mesh patch types a surface may be given by hand.

    ``symmetry`` and ``symmetryPlane`` are distinct OpenFOAM types and both
    are offered. Coupled types -- ``cyclic``, ``mappedWall``,
    ``nonConformalCyclic``, ``nonConformalMappedWall`` and their auxiliary
    patches -- are deliberately absent: they are generated from a validated
    ``surfaceRelations`` record, never typed as a free label that has no
    partner. A choice here is a request; whether a route can build it
    (``empty``, ``wedge``) is checked against the geometry, not assumed.
    """
    PATCH = 'patch'
    WALL = 'wall'
    SYMMETRY = 'symmetry'
    SYMMETRY_PLANE = 'symmetryPlane'
    EMPTY = 'empty'
    WEDGE = 'wedge'


class SurfaceRelationKind(Enum):
    """Plan 49 SR1. What one ``surfaceRelations`` record couples."""
    REGION_INTERFACE_CONFORMAL = 'regionInterfaceConformal'
    REGION_INTERFACE_NON_CONFORMAL = 'regionInterfaceNonConformal'
    #: A cyclic/periodic connection with its transform. Its sides stay
    #: external boundaries; the coupling is the relation's.
    PERIODIC = 'periodic'


class IntentOrigin(Enum):
    """Plan 49 SR1. Where a surface's stored intent came from."""
    #: Chosen by a person (or the local API on their behalf).
    AUTHORED = 'authored'
    #: Converted from an unambiguous legacy setting when the project opened.
    MIGRATED = 'migrated'
    #: Read from the surface's name or the project default, as the meshers
    #: always did, and stored so a rename no longer changes it. For review.
    INFERRED = 'inferred'
    #: Stated by the file the surface was loaded from (a FoamCAD model). It
    #: is read as the surface's own type, like an authored one, and becomes
    #: ``authored`` the first time a person edits it.
    IMPORTED = 'imported'


class IntentState(Enum):
    """Plan 49 SR1 (D7). Whether a surface's or relation's intent can be built.

    An unresolved item is saved as a visibly invalid draft with its reason;
    it is never refused at save and never dropped. Blocking a run or an
    export on it is the validation package's job (SR7).
    """
    VALID = 'valid'
    UNRESOLVED = 'unresolved'


class RelationVerification(Enum):
    """Plan 49 SR1. What the geometry has been measured to say about a relation.

    A saved pair is not proof of shared faces, overlap or a transform that
    maps one side onto the other (plan section 2.1). This records whether
    anyone measured it; SR1 writes only ``unverified``.
    """
    UNVERIFIED = 'unverified'
    VERIFIED = 'verified'
    FAILED = 'failed'


class CFDType(Enum):
    NONE = 'none'
    CELL_ZONE = 'cellZone'
    BOUNDARY = 'boundary'
    INTERFACE = 'interface'


class ZoneMode(Enum):
    """Which side of a zone surface the cell zone is taken from.

    C31-11. ``surfaceZonesInfo.C:34-40`` registers exactly four names --
    ``(inside outside insidePoint none)`` -- and reads them at ``:70-82``
    through ``mode`` (or the older ``cellZoneInside``), but only when the
    surface entry also carries a ``faceZone``. The writer hard-coded
    ``inside``, so a cell zone could only ever be the volume enclosed by the
    surface: an annulus, a jacket, or anything meshed from the *outside* of a
    closed body was unreachable, and so was a zone picked by a seed point.

    ``inside`` is the default because it is what every case written before
    this control said, so an existing project produces the same dictionary.
    """
    #: The volume the closed surface encloses. Needs a closed surface.
    INSIDE = 'inside'
    #: Everything the closed surface does not enclose. Needs a closed surface.
    OUTSIDE = 'outside'
    #: The connected region containing ``insidePoint``; works on open surfaces.
    INSIDE_POINT = 'insidePoint'
    #: No geometric selection at all -- the faceZone is written, the cells are
    #: left to whatever other surfaces claim them.
    NONE = 'none'


class LayerPatchSelector(Enum):
    """How one layer group names the patches it covers.

    C31-11. ``layerParameters.C:265-282`` walks the ``layers`` sub-dictionary
    and turns *every* key into a ``wordRe`` before asking the boundary mesh
    for the patches it matches, so a quoted key is a regular expression and a
    bare one is a literal name. FoamMesh could only ever emit literal names
    resolved from prepared geometry, so "every wall gets three layers" had to
    be re-authored by hand each time the geometry changed.
    """
    #: Today's behaviour: the patches bound to this group on the Geometry page.
    GEOMETRY = 'geometry'
    #: A regular expression, written as a quoted key OpenFOAM reads as one.
    PATTERN = 'pattern'


class RegionType(Enum):
    FLUID = 'fluid'
    SOLID = 'solid'


class ThicknessModel(Enum):
    FIRST_AND_OVERALL = 'firstAndOverall'
    FIRST_AND_EXPANSION = 'firstAndExpansion'
    FINAL_AND_OVERALL = 'finalAndOverall'
    FINAL_AND_EXPANSION = 'finalAndExpansion'
    OVERALL_AND_EXPANSION = 'overallAndExpansion'
    FIRST_AND_RELATIVE_FINAL = 'firstAndRelativeFinal'


class FirstLayerMode(Enum):
    """How snappy's layer stack is sized (Plan 50 IP27, SN-9).

    ``RELATIVE`` writes each layer group's own values, which the sizing
    proposal fills relative to the wall cell -- what every case wrote before.
    ``FIRST_LAYER_HEIGHT`` writes one stack for every growing patch: the
    first layer in metres, an expansion ratio and a count, ``relativeSizes
    false``.
    """
    RELATIVE = 'relative'
    FIRST_LAYER_HEIGHT = 'first_layer_height'


class FeatureSnapType(Enum):
    """Retired: ``snap/featureSnapping`` holds the choice now.

    Kept because :func:`migrateDocument` has to read the value an existing
    project was saved with.
    """
    EXPLICIT = 'explicit'
    IMPLICIT = 'implicit'


class FeatureSnapping(Enum):
    """How snapping pulls points onto feature edges: one choice (DP-5712).

    ``explicit`` snaps to the edges extracted into ``.eMesh`` files,
    ``implicit`` finds them from the surface while snapping, ``none`` snaps
    to the surface only. The writer turns the choice into the two
    ``snapControls`` switches with at most one of them true. Two independent
    switches let a user ask for both (F-41) -- engineer report 17: a person
    picks one way of finding edges, not two at once.
    """
    EXPLICIT = 'explicit'
    IMPLICIT = 'implicit'
    NONE = 'none'


def featureSnapSwitches(choice) -> tuple[bool, bool]:
    """``(implicitFeatureSnap, explicitFeatureSnap)`` for one choice.

    At most one is true (DP-5712); anything unrecognised is the default,
    explicit.
    """
    value = str(getattr(choice, 'value', choice) or '')
    if value == FeatureSnapping.IMPLICIT.value:
        return True, False
    if value == FeatureSnapping.NONE.value:
        return False, False
    return False, True


def isMultiRegionCase(db) -> bool:
    """Do regions or zones meet in this case? (DP-5712)

    ``multiRegionFeatureSnap`` is read by the explicit snapper where points
    sit on more than one region: more than one material point, or a
    geometry that is a cell zone or an interface. A plain single-region case
    has nothing for it to do.
    """
    try:
        if db.elementCount('region') > 1:
            return True
        zoned = (CFDType.CELL_ZONE.value, CFDType.INTERFACE.value)
        return db.elementCount(
            'geometry', lambda _key, element: element['cfdType'] in zoned) > 0
    except Exception:  # noqa: BLE001 - no case, or no such list yet
        return False


class LayerPolicy(Enum):
    """What a layer group asks snappy to do with the patches it covers.

    OpenFOAM 13's annotated ``snappyHexMeshDict`` (lines 373-399) states that
    a patch not mentioned in ``layers {}`` *slides* during layer addition,
    while a patch mentioned with ``nSurfaceLayers 0`` is frozen: "Disable any
    mesh shrinking and layer addition on any point of a patch by setting
    nSurfaceLayers to 0". Omission and zero are therefore two different
    instructions, and until this enum existed only omission was reachable.
    """
    #: Extrude ``nSurfaceLayers`` prisms on the group's patches.
    GROW = 'grow'
    #: Write ``nSurfaceLayers 0``: the patch neither slides nor gains layers.
    FREEZE = 'freeze'
    #: Leave the patch out of ``layers {}`` so it slides with its neighbours.
    INHERIT = 'inherit'


class GapRefinementMode(Enum):
    NONE = 'none'
    INSIDE = 'inside'
    OUTSIDE = 'outside'
    MIXED = 'mixed'


class MeshShrinker(Enum):
    # ``medialAxisMeshMover`` is the only class registered in the OpenFOAM 13
    # externalDisplacementMeshMover selection table, so it is the only value
    # snappyHexMesh can resolve for ``meshShrinker``.
    MEDIAL_AXIS = 'displacementMedialAxis'


class OptionalToggle(Enum):
    """A switch that can also be left alone.

    ``BoolType`` coerces to true or false, so it cannot say "I have no opinion".
    These controls are ones OpenFOAM already has a default for; writing our own
    value into every case would silently change meshes that were tuned before
    the control existed.  DEFAULT means the key is not written at all.
    """
    DEFAULT = 'default'
    ON = 'on'
    OFF = 'off'


class FeatureSubsetBox(Enum):
    """Which side of a box ``surfaceFeatures`` keeps feature edges on.

    Plan 37 UF19. v13 reads ``insideBox`` and ``outsideBox`` as an ``if`` /
    ``else if`` (surfaceFeatures.C:255-274), so a dictionary with both keeps
    the inside box and silently ignores the other. One choice, one key.
    """
    NONE = 'none'
    INSIDE_BOX = 'insideBox'
    OUTSIDE_BOX = 'outsideBox'


class BoundaryPatchType(Enum):
    """The ``type`` of a background-mesh face in ``blockMeshDict``."""
    PATCH = 'patch'
    WALL = 'wall'
    SYMMETRY = 'symmetry'
    EMPTY = 'empty'


class BackgroundEdgeKind(Enum):
    """The shape a background block edge really follows.

    A straight edge between two vertices is blockMesh's default and needs no
    entry; these are the four interpolations it reads when the edge is curved.
    Without them a curved duct is a faceted one, and the faceting is on the
    *background* mesh, where snappy cannot repair it.
    """

    ARC = 'arc'
    SPLINE = 'spline'
    POLYLINE = 'polyLine'
    BSPLINE = 'BSpline'


#: One vertex of an authored background topology.
backgroundVertex = {
    'x': FloatType().setDefault(0.0),
    'y': FloatType().setDefault(0.0),
    'z': FloatType().setDefault(0.0),
}

#: One hexahedral block. ``vertices`` is the eight indices in blockMesh's own
#: order; the grading fields take either a ratio or a segmented profile such
#: as ``(0.2 0.3 4) (0.6 0.4 1) (0.2 0.3 0.25)``.
backgroundBlock = {
    'name': TextType().setOptional(),
    'vertices': TextType().setOptional(),
    'numCellsX': IntType().setLowLimit(1).setDefault(10),
    'numCellsY': IntType().setLowLimit(1).setDefault(10),
    'numCellsZ': IntType().setLowLimit(1).setDefault(10),
    # Plan 37 UF12 (DP-1033). blockMesh states a ratio as last cell over
    # first, so a ratio above one already packs the cells at the *start*; the
    # retired "toward start" switch wrote the reciprocal and put them at the
    # end. A side is chosen now, with a ratio that is always largest over
    # smallest. Start and End follow the block's own vertex order. Custom
    # profile hands the direction to the typed text; any other choice makes
    # that text a display of the preset, regenerated from it. Each direction
    # is its side, its ratio and its text, in the order the editor shows.
    'gradingXFine': EnumType(BlockGradingFine).setDefault(
        BlockGradingFine.CUSTOM_PROFILE),
    'gradingXRatio': FloatType().setLowLimit(1).setDefault(1),
    'gradingX': TextType().setDefault('1'),
    'gradingYFine': EnumType(BlockGradingFine).setDefault(
        BlockGradingFine.CUSTOM_PROFILE),
    'gradingYRatio': FloatType().setLowLimit(1).setDefault(1),
    'gradingY': TextType().setDefault('1'),
    'gradingZFine': EnumType(BlockGradingFine).setDefault(
        BlockGradingFine.CUSTOM_PROFILE),
    'gradingZRatio': FloatType().setLowLimit(1).setDefault(1),
    'gradingZ': TextType().setDefault('1'),
    'zone': TextType().setOptional(),
}

#: One curved edge between two authored vertices.
backgroundEdge = {
    'kind': EnumType(BackgroundEdgeKind).setDefault(BackgroundEdgeKind.ARC),
    'start': IntType().setLowLimit(0).setDefault(0),
    'end': IntType().setLowLimit(0).setDefault(0),
    'points': TextType().setOptional(),
}

#: One named patch of an authored background topology. ``category`` is what
#: the user meant the face to be; the name is theirs, not a generated label.
backgroundPatch = {
    'name': TextType().setOptional(),
    'type': EnumType(BoundaryPatchType).setDefault(BoundaryPatchType.PATCH),
    'category': EnumType(BoundaryCategory).setDefault(
        BoundaryCategory.UNCLASSIFIED),
    'group': TextType().setOptional(),
    'faces': TextType().setOptional(),
}

#: One ``mergePatchPairs`` entry, joining two authored patches into an
#: internal face.
backgroundMergePair = {
    'master': TextType().setOptional(),
    'slave': TextType().setOptional(),
}


geometry = {
    'gType': EnumType(GeometryType),
    'volume': IntType().setOptional(),
    'name': TextType(),
    # Which geometry artifact this row stands for. A boundary lives in two
    # stores -- the artifact's patch manifest, which is what gets meshed, and
    # this row, which is what the tree lists -- and until now the only thing
    # tying them together was the name, so a rename or a split on the Repair
    # page silently orphaned the row (R169). Optional: a row a project saved
    # before this field existed simply has no id, and is matched by name as
    # it always was.
    'geometryId': TextType().setOptional(),
    # Which boundary of that artifact, by the uuid the import minted. The id
    # above ties the row to the file; this ties it to the patch, and only the
    # name did that before (DP-383). The name is not enough: every STEP body
    # is faced face0..faceN from zero, so a second CAD file collides with the
    # first, and the tree -- which must show unique names -- quietly makes the
    # second one face01 while the manifest keeps face0. Optional for the same
    # reason geometryId is: a row saved before this field existed has none.
    'patchUuid': TextType().setOptional(),
    # DP-419. Which body of that artifact, for a volume row. The import
    # records one region per CAD body and the tree showed none of them, so a
    # two-body STEP arrived as loose surfaces: no volume row, nothing for the
    # CellZone radio to sit on, and a Gmsh cell zone named after whatever the
    # STEP called its solid. Optional, for the same reason the two above are.
    'regionUuid': TextType().setOptional(),
    'shape': EnumType(Shape),
    'cfdType': EnumType(CFDType),
    'nonConformal': BoolType(False),
    'interRegion': BoolType(False),
    # Plan 49 SR1. What a surface is for, in three separate fields: the
    # topology (`surfaceRole`), the purpose handed to the solver set-up as a
    # hint (`boundaryCategory`, never a field boundary condition) and, for an
    # external boundary only, the mesh patch type. Coupling is not stored
    # here: it is the `surfaceRelations` record naming this row. All unset on
    # a row nobody has assessed, which the meshers read through the legacy
    # `cfdType`/switches above exactly as before; `migrateDocument` assesses
    # every saved surface (`foammesh.db.surface_intent`). The three legacy
    # fields stay until SR4/SR5 move the writers over.
    'surfaceRole': EnumType(SurfaceRole).setOptional().setDefault(None),
    'boundaryCategory': EnumType(BoundaryCategory).setOptional()
    .setDefault(None),
    'meshPatchType': EnumType(MeshPatchType).setOptional().setDefault(None),
    # Authored, migrated from an unambiguous legacy value, or inferred from
    # the name (for review).
    'intentOrigin': EnumType(IntentOrigin).setOptional().setDefault(None),
    # D7. The model carries its own validation state: an intent that cannot
    # be built is saved as an unresolved draft with its reason, not refused
    # and not lost. Recomputed on every commit (`Configurations.commit`).
    'intentState': EnumType(IntentState).setOptional().setDefault(None),
    'intentIssue': TextType().setOptional().setDefault(''),
    # DP-6678 (R19). A jump surface's kind, and the form its pair of patches
    # is exported in (unset: conformal, a ``cyclic`` pair). Unset on every
    # other role.
    'jumpKind': EnumType(JumpKind).setOptional().setDefault(None),
    'couplingForm': EnumType(PairForm).setOptional().setDefault(None),
    'path': TextType().setOptional(),
    'point1': VectorComposite().schema(),
    'point2': VectorComposite().setDefault(1, 1, 1).schema(),
    'radius': FloatType().setDefault(1),
    # LY13-D3 (A-088a). A cylinder's bore: 0 is the solid cylinder, a positive
    # value makes a pipe wall between `innerRadius` and `radius` (the outer).
    'innerRadius': FloatType().setLowLimit(0).setOptional().setDefault(0),
    'castellationGroup': IntType().setOptional().setDefault(None),
    'layerGroup': IntType().setOptional().setDefault(None),
    'slaveLayerGroup': IntType().setOptional().setDefault(None),
    # DP-421. A point inside the region a volume row stands for. An interface
    # that carves a cell zone is written `mode insidePoint`, because `inside`
    # means "the volume this surface encloses" and an interface encloses
    # nothing, and `surfaceZonesInfo.C:79-82` makes the point mandatory under
    # that mode. The region owns the point, not the refinement group: it is a
    # fact about the body, and the geometry split that produces the interface
    # is what measures it.
    'zoneInsidePoint': VectorComposite().schema(),
    # (0 0 0) is a coordinate a user may legitimately mean, so "recorded" is
    # carried separately from the value rather than inferred from it.
    'zoneInsidePointSet': BoolType(False),
}

region = {
    'name': TextType(),
    'type': EnumType(RegionType),
    'point': VectorComposite().schema()
}

#: Plan 37 UF16. A point, in metres, whose connected space is to stay out of
#: the mesh: a statement about a space, checked before the run
#: (``core/mesh/exclude_points.py``), and the mesh is tested for it after the
#: run (``core/quality/excluded_spaces.py``). It is an ``outsidePoints`` entry
#: (``refinementParameters.C``, ``dimLength``) only in a case with no region
#: seed: with one the seeds alone say what is kept (DP-7983).
excludePoint = {
    'name': TextType(),
    'point': VectorComposite().schema(),
}

surfaceRefinement = {
    'groupName': TextType(),
        # surfaceFeatures selects edges whose faces meet at LESS than this angle;
        # 150 is the OpenFOAM standard (cube edges at 90 deg are captured).
        # Verified live on v13: 30 extracts zero edges from a cube.
        'includedAngle': FloatType().setRange(0, 180).setDefault(150),
    # DP-581 (field audit 0924 snappy-front D8). Level 0 is legal for both:
    # OF13 refuses only a negative level (`refinementSurfaces.C`), a maximum
    # of 0 leaves the surface at the background size, and a feature level of
    # 0 is how a group asks for no feature refinement without being unbound.
    'surfaceRefinement': {
        'minimumLevel': IntType().setRange(0, 10).setDefault(1),
        'maximumLevel': IntType().setRange(0, 10).setDefault(1)
    },
    'featureEdgeRefinementLevel': IntType().setRange(0, 10).setDefault(1),
    # C31-08. Extra refinement inside a narrow gap, expressed the way
    # Foundation 13 expresses it: an *increment* on this surface's maximum
    # level. ``refinementSurfaces.C:100-110`` reads ``gapLevelIncrement`` per
    # surface (and again per ``regions`` entry) with the castellatedMeshControls
    # value as its default, and forms ``gapLevel = maxLevel + increment``.
    # The ESI ``gapLevel (a b c)`` triple and ``gapMode`` are *not* read by
    # Foundation 13 -- neither name appears in ``libsnappyHexMesh.so`` -- so
    # they stay absent. Unset means "inherit the case-wide increment".
    'gapLevelIncrement': IntType().setLowLimit(0).setOptional().setDefault(None),
    # C31-11. ``refinementSurfaces.C:141`` reads ``perpendicularAngle`` per
    # surface with ``readIfPresent``, and ``snappyRefineDriver.C:1005`` hands
    # it to the baffle removal pass: cells are refined where the surface meets
    # the base grid at less than this angle. Unset means the key is absent and
    # v13 keeps its own ``-great`` sentinel, i.e. the pass does nothing --
    # which is exactly what every case written before this control did.
    #
    # DP-21. Stored in degrees, as the label and the ``'unit': 'deg'`` field
    # metadata have always said; v13 reads this one key raw, so
    # ``CaseBuilder._add_perpendicular_angle`` converts on the way into the
    # dictionary. The stored number's meaning never changed, only the
    # writer's translation of it, so no saved project needs migrating.
    #
    # The range stays 0..180 and is deliberately not narrowed to 0..90. The
    # mesher compares ``mag(n & nearestNormal) < sin(angle)``, so the control
    # saturates at 90 degrees -- ``sin`` = 1, every face admitted -- and
    # 90..180 mirrors 0..90 rather than meaning anything new. Every value in
    # the shipped range is therefore single-valued and non-negative under
    # ``sin``; none of it is the pre-DP-21 lottery. Narrowing would make
    # ``setValue`` raise on a value a project already holds, which is a
    # harder migration than the units fix it would be riding along with.
    'perpendicularAngle': FloatType().setRange(0, 180).setOptional().setDefault(None),
    # C31-11. ``patchInfo`` is handed to ``polyPatch::New`` verbatim
    # (``meshRefinement.C:1947``), so ``inGroups`` in it is the patch group
    # the meshed patch joins -- the same mechanism that makes ``walls`` or
    # ``background`` addressable as one name in every later dictionary.
    # Space-separated; empty means no ``inGroups`` entry, so an existing
    # case's ``constant/polyMesh/boundary`` is unchanged.
    'patchGroups': TextType().setOptional().setDefault(''),
    # C31-11. Which side of a zone surface the cell zone is taken from. Only
    # read when the entry also writes a ``faceZone``, i.e. on a cellZone
    # surface. See ZoneMode.
    'zoneMode': EnumType(ZoneMode).setDefault(ZoneMode.INSIDE),
    # ``surfaceZonesInfo.C:79-82``: with ``mode insidePoint`` the point is
    # mandatory (``lookup<point>("insidePoint", dimLength)``), so it is
    # written whenever that mode is chosen and never otherwise.
    'zoneInsidePoint': VectorComposite().schema(),
    # LY13-D1 (DP-2372). The point above starts at (0 0 0), which is also a
    # place a seed can be. This is set when a coordinate is given, so an
    # unplaced seed is told from one typed at the origin.
    'zoneInsidePointSet': BoolType(False),
}

#: One ``(distance level)`` pair of a ``refinementRegions`` distance ramp.
refinementBand = {
    'distance': FloatType().setLowLimit(0, False).setDefault(1.0),
    'level': IntType().setRange(0, 10).setDefault(1),
}

#: One ``(distance level)`` pair of a ``features`` entry's distance ramp.
#:
#: C31-11. ``refinementFeatures.C:188-231`` reads ``levels`` as a
#: ``List<Tuple2<scalar, label>>`` and refines each band in turn, falling back
#: to a single ``level`` only when ``levels`` is absent. The writer only ever
#: emitted the single ``level``, so refinement that eases off with distance
#: from a feature edge -- the thing that keeps a level-5 edge from dragging a
#: level-5 shell through the whole boundary layer -- had no control.
#:
#: ``groupName`` names the surface-refinement row this band belongs to, so a
#: ramp is per refinement group in the same way ``featureEdgeRefinementLevel``
#: already is. It is not nested inside that row because a nested keyed list is
#: not part of the AF2 collection surface: the facade cannot create or patch
#: one, so a band authored there could not be saved through the same path
#: every other repeated control uses.
featureBand = {
    'groupName': TextType(),
    'distance': FloatType().setLowLimit(0, False).setDefault(1.0),
    'level': IntType().setRange(0, 10).setDefault(1),
}

volumeRefinement = {
    'groupName': TextType(),
    'mode': EnumType(RefinementRegionMode).setDefault(RefinementRegionMode.INSIDE),
    'distance': FloatType().setLowLimit(0, False).setDefault(1.0),
    'volumeRefinementLevel': IntType().setRange(0, 10).setDefault(1),
    # C31-08. ``mode distance`` in Foundation 13 reads a *list* of
    # ``(distance level)`` pairs and refines each band separately, so one
    # region can hold a wake at level 3 close in and level 1 further out. The
    # writer only ever emitted one pair, which made the ramp unreachable.
    # Empty means "use ``distance``/``volumeRefinementLevel`` as the single
    # band", which is what every project saved before this field said.
    'bands': IntKeyList(refinementBand),
    # C31-08. ``insideSpan``/``outsideSpan`` size cells by how many of them
    # must fit across the local span of the surface; ``refinementRegions.C:574``
    # looks this up with ``dict.lookup``, i.e. it is mandatory for those two
    # modes and read for no other.
    'cellsAcrossSpan': IntType().setLowLimit(1).setDefault(5),
}

layer = {
    'groupName': TextType(),
    # F-39. `grow` writes the count, `freeze` writes `nSurfaceLayers 0`, and
    # `inherit` leaves the patch out of `layers {}` entirely. See LayerPolicy.
    'layerPolicy': EnumType(LayerPolicy).setDefault(LayerPolicy.GROW),
    # The low limit was 1, which made `nSurfaceLayers 0` -- v13's own spelling
    # for "freeze this patch" -- unsaveable and unwritable. Zero is now a
    # value, and it means the same thing the FREEZE policy does.
    'nSurfaceLayers': IntType().setLowLimit(0),
    'thicknessModel': EnumType(ThicknessModel).setDefault(ThicknessModel.FINAL_AND_EXPANSION),
    'relativeSizes': BoolType(True),
    # DP-599 (field audit 0924 snappy-back D9). These took any number, and a
    # negative thickness or ratio was refused only when the dictionary was
    # built (``CaseBuilder._canonical_layer_values``). The writer's own rule
    # is now the entry rule: each value, minimum included, is above zero. A
    # ratio below 1 is legal (layers thinning away from the wall), so it is
    # not refused.
    'firstLayerThickness': FloatType().setLowLimit(0, False).setDefault(0.3),
    'finalLayerThickness': FloatType().setLowLimit(0, False).setDefault(0.5),
    # DP-9234. 1.2 of the cell: the three models that read it then give an
    # expansion of 1 or more and a first layer above the minimum (3 layers).
    'thickness': FloatType().setLowLimit(0, False).setDefault(1.2),
    'expansionRatio': FloatType().setLowLimit(0, False).setDefault(1.2),
    'minThickness': FloatType().setLowLimit(0, False).setDefault(0.3),
    # C31-11. See LayerPatchSelector. ``geometry`` is the default because it
    # is what every layer group written before this field did, so an existing
    # project writes the same ``layers {}`` block.
    'patchSelector': EnumType(LayerPatchSelector).setDefault(
        LayerPatchSelector.GEOMETRY),
    # The regular expression, unquoted. The writer quotes it, because a
    # quoted key is how OpenFOAM tells a ``wordRe`` pattern from a literal
    # patch name (``layerParameters.C:271-275``).
    'patchPattern': TextType().setOptional().setDefault(''),
}


interfacePair = {
    'name': TextType(),
    'enabled': BoolType(True),
    'masterScopeToken': TextType(),
    'slaveScopeToken': TextType(),
    'coupling': EnumType(InterfaceCoupling).setDefault(InterfaceCoupling.CONFORMAL),
    # DP-6678. A periodic (cyclic) pair's form; none = the method's own.
    'form': EnumType(PairForm).setOptional().setDefault(None),
    'transform': EnumType(InterfaceTransform).setDefault(
        InterfaceTransform.COINCIDENT),
    'matchTolerance': FloatType().setLowLimit(0, False).setDefault(1e-6),
    'translationX': FloatType().setDefault(0.0),
    'translationY': FloatType().setDefault(0.0),
    'translationZ': FloatType().setDefault(0.0),
    'rotationCentreX': FloatType().setDefault(0.0),
    'rotationCentreY': FloatType().setDefault(0.0),
    'rotationCentreZ': FloatType().setDefault(0.0),
    'rotationAxisX': FloatType().setDefault(0.0),
    'rotationAxisY': FloatType().setDefault(0.0),
    'rotationAxisZ': FloatType().setDefault(1.0),
    'rotationAngleDegrees': FloatType().setRange(-360, 360).setDefault(0.0),
}


#: Plan 49 SR1. The one authoritative record of a region interface or a
#: periodic pair (plan section 3). A surface's controls edit this record; no
#: surface holds a second copy of the coupling. Each side is followed by its
#: geometry row key and, more durably, by the prepared patch uuid that row was
#: imported as; the label is the side's last-known name, kept so a relation
#: whose surface was deleted or replaced still says which surface it meant.
#: Regions are ``geometry:<row key>`` of the row whose cell zone the region
#: is, or ``surrounding`` -- the region on the other side of a zone-carving
#: surface, as the mesh finds it. ``state`` is the model's validation verdict
#: (recomputed on every commit); ``verification`` is what the geometry was
#: measured to say, which nothing in SR1 measures.
surfaceRelation = {
    'relationId': TextType(),
    'name': TextType().setOptional().setDefault(''),
    'kind': EnumType(SurfaceRelationKind),
    'ownerSurface': IntType().setOptional().setDefault(None),
    'ownerPatchUuid': TextType().setOptional().setDefault(''),
    'ownerLabel': TextType().setOptional().setDefault(''),
    'neighbourSurface': IntType().setOptional().setDefault(None),
    'neighbourPatchUuid': TextType().setOptional().setDefault(''),
    'neighbourLabel': TextType().setOptional().setDefault(''),
    # A conformal interface may be one shared source surface: both sides are
    # the owner surface, split into its two region patches by the mesh.
    'sharedSurface': BoolType(False),
    'ownerRegion': TextType().setOptional().setDefault(''),
    'neighbourRegion': TextType().setOptional().setDefault(''),
    'transform': EnumType(InterfaceTransform).setDefault(
        InterfaceTransform.COINCIDENT),
    'matchTolerance': FloatType().setLowLimit(0, False).setDefault(1e-6),
    'translationX': FloatType().setDefault(0.0),
    'translationY': FloatType().setDefault(0.0),
    'translationZ': FloatType().setDefault(0.0),
    'rotationCentreX': FloatType().setDefault(0.0),
    'rotationCentreY': FloatType().setDefault(0.0),
    'rotationCentreZ': FloatType().setDefault(0.0),
    'rotationAxisX': FloatType().setDefault(0.0),
    'rotationAxisY': FloatType().setDefault(0.0),
    'rotationAxisZ': FloatType().setDefault(1.0),
    'rotationAngleDegrees': FloatType().setRange(-360, 360).setDefault(0.0),
    'state': EnumType(IntentState).setDefault(IntentState.VALID),
    'stateReason': TextType().setOptional().setDefault(''),
    'verification': EnumType(RelationVerification).setDefault(
        RelationVerification.UNVERIFIED),
    # Plan 49 SR3. What the measurement said, with its numbers, and a digest
    # of what it measured (the sides, their files and the transform). A
    # verdict whose digest no longer matches the relation is stale and is
    # put back to `unverified` on the next commit.
    'verificationReason': TextType().setOptional().setDefault(''),
    'verificationKey': TextType().setOptional().setDefault(''),
    # DP-6810. Set when the two separate sides of a conformal interface are
    # known to lie on the same faces (a FoamCAD pair, coincident by
    # construction): the patch identities of the two sides it is known for,
    # ``<owner patch uuid>|<neighbour patch uuid>``. An edit that keeps the
    # sides keeps it; any change of either side clears it on the next
    # commit (`surface_intent.refresh_surface_intent`). snappyHexMesh builds
    # such a pair as one shared surface; it reads this, not ``origin``.
    'coincidentSides': TextType().setOptional().setDefault(''),
    'origin': EnumType(IntentOrigin).setDefault(IntentOrigin.AUTHORED),
    # Which legacy record a migrated relation was converted from
    # (`interfacePairs/<key>` or `geometry/<key>`), so a second open never
    # converts it twice. Plan 49 SR3: a periodic relation is also *edited*
    # through the row named here (`interfacePairs/<key>` on the Geometry
    # page, `gmsh/periodicPairs/<key>` on the Gmsh Periodic page) until SR8
    # gives the relation store its own controls; every commit carries that
    # row's sides and transform into the relation
    # (`surface_intent.sync_periodic_relations`).
    'legacySource': TextType().setOptional().setDefault(''),
    # DP-6678. The form a periodic pair states: ``conformal`` or
    # ``nonConformal``. Carried here on every commit from the pair row's
    # ``form`` (`surface_intent.sync_periodic_relations`). Empty when the row
    # states none: the pair then has the form its meshing method makes by
    # itself (Gmsh conformal, snappyHexMesh non-conformal), which
    # `surface_intent.relation_form` answers. Empty on a region interface,
    # whose form is its kind.
    'couplingForm': TextType().setOptional().setDefault(''),
}


class FineZoneMethod(Enum):
    """Plan 58: how the base grid grows away from its fine zone."""
    NONE = 'none'
    FINE_ZONE = 'fine_zone'
    BANDS = 'bands'


class SizePatternAxis(Enum):
    """Plan 58: the axis a size band or a steady size change runs along."""
    X = 'x'
    Y = 'y'
    Z = 'z'


# --------------------------------------------------------------------------- #
# Gmsh collection element schemas
# --------------------------------------------------------------------------- #


def _growth():
    """Plan 58. How many times larger each element is than the one before."""
    return FloatType().setLowLimit(1, False).setDefault(1.2)


gmshSizeField = {
    'name': TextType(),
    'enabled': BoolType(True),
    'priority': IntType().setRange(0, 100).setDefault(0),
    'fieldType': EnumType(GmshSizeFieldType).setDefault(
        GmshSizeFieldType.DISTANCE_THRESHOLD),
    # Scope names prepared surfaces for distance fields; analytic shapes
    # (box/ball/cylinder/frustum) ignore it and use their own geometry.
    # DP-531. So it is optional here: an analytic field stores none, and a
    # field that does need one is refused for its absence at plan time
    # (`size_fields.SizeField.needs_scope`) and by the panel before that.
    'scopeToken': TextType().setOptional().setDefault(''),
    'sizeInside': FloatType().setLowLimit(0, False).setDefault(0.01),
    'sizeOutside': FloatType().setLowLimit(0, False).setDefault(0.1),
    'distanceMin': FloatType().setLowLimit(0, True).setDefault(0.0),
    'distanceMax': FloatType().setLowLimit(0, False).setDefault(0.1),
    # Ball and cylinder centre; the frustum's first end point.
    'centre': VectorComposite().setDefault(0.0, 0.0, 0.0).schema(),
    # WP-01 F-16. A Gmsh Box field is two opposite corners. This used to be
    # `centre` plus an `extent`, and the runner then wrote XMin=centre.x and
    # XMax=centre.x+extent.x -- so the label said "centre" while the number
    # was a corner, and a box "centred" on the origin actually sat entirely in
    # the positive octant. The two corners are now asked for directly.
    'boxMin': VectorComposite().setDefault(0.0, 0.0, 0.0).schema(),
    'boxMax': VectorComposite().setDefault(0.1, 0.1, 0.1).schema(),
    'radius': FloatType().setLowLimit(0, False).setDefault(0.05),
    # WP-01 F-16. A frustum has a radius at each end -- that is what makes it a
    # frustum rather than a cylinder. The runner used to copy one radius pair
    # onto both ends, so every frustum meshed as a tube.
    'radiusEnd': FloatType().setLowLimit(0, False).setDefault(0.1),
    'axis': VectorComposite().setDefault(0.0, 0.0, 1.0).schema(),
    'thickness': FloatType().setLowLimit(0, True).setDefault(0.0),
    # Plan 30 WP12. `Distance.Sampling`: how many points each scoped entity is
    # sampled at when the distance field is built. Too few and the ramp is
    # blocky on a curved face; Gmsh's own default is 20.
    'sampling': IntType().setRange(2, 1000).setDefault(20),
    # Plan 30 WP12, curvature rows only. `Curvature.Delta` is the finite
    # difference step the curvature is evaluated over, and the two limits are
    # the curvature range that maps onto sizeInside..sizeOutside.
    'curvatureDelta': FloatType().setLowLimit(0, False).setDefault(0.001),
    'curvatureMin': FloatType().setLowLimit(0, True).setDefault(0.0),
    'curvatureMax': FloatType().setLowLimit(0, False).setDefault(1.0),
    # Only read by math_eval rows. Validated against an allowlist of names and
    # costed against the domain before a job is accepted.
    # DP-610. The default was `0.01`, which that check refuses as a constant
    # size, so a new row's defaults could never run. A new row now starts
    # from a size that grows away from the origin; saved rows keep theirs.
    'expression': TextType().setDefault('0.01 + 0.05*sqrt(x*x + y*y + z*z)'),
    # Plan 58, the size patterns only (`core/gmsh/size_patterns.py`). They
    # share the corners, the centre, the radius and the two sizes above.
    # ``direction`` is where something points -- the flow, the normal of a
    # plane, a line -- so its length means nothing; ``axis`` above is a
    # length vector and could not carry it.
    'direction': VectorComposite().setDefault(1.0, 0.0, 0.0).schema(),
    'growthMin': {'x': _growth(), 'y': _growth(), 'z': _growth()},
    'growthMax': {'x': _growth(), 'y': _growth(), 'z': _growth()},
    'growthBefore': _growth(),
    'growthAfter': _growth(),
    'growth': _growth(),
    'wakeWidening': FloatType().setLowLimit(0, True).setDefault(0.1),
    'bandAxis': EnumType(SizePatternAxis).setDefault(SizePatternAxis.X),
    'bandFrom': FloatType().setDefault(0.0),
    'bandTo': FloatType().setDefault(0.1),
    'planeHeight': FloatType().setLowLimit(0, True).setDefault(0.0),
    'sizeStart': FloatType().setLowLimit(0, False).setDefault(0.01),
    'sizeEnd': FloatType().setLowLimit(0, False).setDefault(0.1),
}


#: Plan 29 WP8. One imported surface, one target size. A distance field with a
#: prepared scope could already express this, but only by hand and only for a
#: face group the geometry catalogue had prepared; refining a single face was
#: not reachable at all. Each row compiles to a Distance+Threshold pair in
#: `core/gmsh/size_fields.py`, which is why there is no field-type choice here.
gmshSurfaceSize = {
    'name': TextType(),
    'enabled': BoolType(True),
    # A Gmsh surface tag, 1-based in import order -- the same numbering the
    # prepared-geometry scope maps and `surfaceNames` are keyed on.
    'surfaceId': IntType().setLowLimit(1).setDefault(1),
    # Plan 33 W-G1. The prepared boundary that number stood for, stamped when
    # the row is written. A tag is a position in import order, so every edit
    # that renumbers the imported surfaces moved every saved row onto a
    # different face; the reference is what the tag is resolved from at
    # derivation time, and a row whose boundary is gone is refused by name
    # rather than pointed somewhere else. Empty on a case saved before this.
    #
    # DP-412. Optional, and it has to be: nobody types this. It is stamped by
    # `_stamp_surface_reference` from the tag, *after* the patch is
    # normalized, so a required field here refused the row before the thing
    # that fills it ever ran. Every Add on the per-surface size panel sends
    # the whole editor set, blank reference included, so every row a human or
    # a harness added was answered with "entity value failed validation" and
    # no row -- MEASURED on 34 Gmsh legs of the Plan 34 campaign.
    'surfaceRef': TextType().setOptional().setDefault(''),
    'targetSize': FloatType().setLowLimit(0, False).setDefault(0.005),
    # How far the size ramps back to the global target. Zero means "one global
    # cell", derived at plan time, because a Threshold with no ramp is a step
    # change in cell size and Gmsh rejects it outright.
    'blendDistance': FloatType().setLowLimit(0, True).setDefault(0.0),
    'priority': IntType().setRange(0, 100).setDefault(0),
}


gmshCurveControl = {
    'name': TextType(),
    'enabled': BoolType(True),
    # A surface scope is intentional: the control applies to the boundary
    # curves of the selected prepared face group, which is what the geometry
    # catalogue can highlight.
    'scopeToken': TextType(),
    'mode': EnumType(GmshCurveMode).setDefault(GmshCurveMode.TRANSFINITE),
    # Elements along the curve. Gmsh's setTransfiniteCurve takes *nodes*, so
    # the derivation adds one; the runner used to pass this straight through
    # and every transfinite curve came back one element short (F-26).
    'segments': IntType().setRange(1, 10000).setDefault(10),
    'law': EnumType(GmshTransfiniteLaw).setDefault(GmshTransfiniteLaw.PROGRESSION),
    'coefficient': FloatType().setLowLimit(0, False).setDefault(1.0),
    # Plan 31 CP-08. Which end of the curve the small elements go to.
    # MEASURED: Gmsh carries the grading direction in the *sign* of the
    # coefficient -- on an 0.8 m edge, Progression 1.4 spaced nine nodes
    # 0.023 .. 0.245 m and -1.4 spaced them 0.245 .. 0.023. The coefficient
    # here stays positive, because a negative growth rate is not something a
    # user means, and the direction is asked for on its own. Without this
    # there was no way to put the fine end where the wall is.
    'reverseGrading': BoolType(False),
    # Plan 30 WP12. A transfinite curve on its own only distributes nodes
    # along an edge; the surface still meshes unstructured. This asks for the
    # structured surface as well, which needs a CAD surface with three or four
    # corners -- a tessellated import has none, and the run says so.
    'transfiniteSurface': BoolType(False),
    # DP-6164. The arrangement the structured surface is built with; Left is
    # Gmsh's default and what every row used before this field existed.
    'surfaceArrangement': EnumType(GmshSurfaceArrangement).setDefault(
        GmshSurfaceArrangement.LEFT),
    # Plan 31 FC-C. Which corners Gmsh should interpolate between, as point
    # tags, blank to let it choose. It only matters on a face with more than
    # four candidate corners, and there it is the whole difference between a
    # mesh and no mesh.
    #
    # MEASURED on Gmsh 4.15.2, on a box whose front face is split in the
    # middle of one edge so that the face has five corner points and four
    # real ones (plans/evidence/plan31/fcc-structured/transfinite-tuning.json):
    #
    #   * named nothing -- `generate` raised "Surface 6 is transfinite but
    #     has 5 corners" and the whole run died;
    #   * named the four real corners -- 32 triangles, which is the 4x4 grid
    #     of 16 quadrilaterals the node counts asked for;
    #   * named the same four scrambled -- 32 again, so the order is Gmsh's
    #     business and not the user's;
    #   * named three real corners and one point that is not on the face at
    #     all -- 44 triangles, silently. Gmsh does not check membership, so
    #     the run does, and says which corners the face actually has.
    #
    # DP-412, the same defect one field over: "blank to let it choose" is the
    # documented default and a required TextType refuses blank, so a curve
    # control added without naming corners was refused the same way. Not
    # measured in the campaign only because it writes no curve controls.
    'cornerPoints': TextType().setOptional().setDefault(''),
    'localSize': FloatType().setLowLimit(0, False).setDefault(0.01),
    'priority': IntType().setRange(0, 100).setDefault(0),
}


gmshVolumeControl = {
    'name': TextType(),
    'enabled': BoolType(True),
    'scopeToken': TextType(),
    # Plan 30 WP12, F-26. `regionType` used to live here. Nothing read it: the
    # only `region_type` the polyMesh writer consumes comes from the prepared
    # geometry's regions, never from a Gmsh volume control, so choosing
    # "solid" here published exactly the same cell zone as "fluid". Excluding
    # a volume is what `included` does, and that one is real.
    'included': BoolType(True),
    # Plan 36 RP11. What this solid is -- fluid or solid -- as "how many
    # fluid regions?" typed it. Unlike the removed `regionType` it is read:
    # the Gmsh publish passes it as the cell zone's region type, and the
    # solids view and detection answer from it. None: nobody typed it.
    'volumeType': EnumType(RegionType).setOptional().setDefault(None),
    'targetSize': FloatType().setOptional().setDefault(None).setLowLimit(0, False),
    'transfinite': BoolType(False),
    'priority': IntType().setRange(0, 100).setDefault(0),
}


gmshPeriodicPair = {
    'name': TextType(),
    'enabled': BoolType(True),
    'masterScopeToken': TextType(),
    'slaveScopeToken': TextType(),
    # DP-6678. The pair's form; none = the method's own (Gmsh: conformal).
    # An affine pair has no form: it is a native Gmsh periodicity only.
    'form': EnumType(PairForm).setOptional().setDefault(None),
    'transform': EnumType(GmshPeriodicTransform).setDefault(
        GmshPeriodicTransform.TRANSLATION),
    'translation': VectorComposite().setDefault(0.0, 0.0, 0.0).schema(),
    'rotationCentre': VectorComposite().setDefault(0.0, 0.0, 0.0).schema(),
    'rotationAxis': VectorComposite().setDefault(0.0, 0.0, 1.0).schema(),
    'rotationAngleDegrees': FloatType().setRange(-360, 360).setDefault(0.0),
    # Plan 41 GN11 (M-33). The linear part of an affine pair, one row each;
    # the translation above is its fourth column.
    'affineRowX': VectorComposite().setDefault(1.0, 0.0, 0.0).schema(),
    'affineRowY': VectorComposite().setDefault(0.0, 1.0, 0.0).schema(),
    'affineRowZ': VectorComposite().setDefault(0.0, 0.0, 1.0).schema(),
    'matchTolerance': FloatType().setLowLimit(0, False).setDefault(1e-6),
}


schema = {
    CONFIGURATIONS_VERSION_KEY: IntType().setDefault(CURRENT_CONFIGURATIONS_VERSION),
    'step': EnumType(Step).setDefault(Step.GEOMETRY),
    'mesh': {
        'engine': EnumType(MeshEngine).setDefault(MeshEngine.UNSELECTED),
        # Plan 28. Added without bumping CURRENT_CONFIGURATIONS_VERSION on
        # purpose: the loader has no migration ladder and refuses any version
        # it does not recognise, so a bump would make every existing project
        # unopenable. It does fill absent leaves from the schema, so an old
        # project simply reads the default.
        'targetSolver': EnumType(TargetSolver).setDefault(
            TargetSolver.UNSELECTED),
        # Plan 40 UXA1 (F1a, F1b). Coarse / Medium / Fine resolve every size
        # the user left unset (core/sizing/derive.py). A saved case that holds
        # no preset opens on Coarse, which is the rule it always ran on
        # (diagonal / 40), so nothing changes under it.
        'sizePreset': EnumType(MeshSizePreset).setDefault(
            MeshSizePreset.MEDIUM),
        # Plan 54 R1 (R0 decision 2). The physics preset chosen, which was
        # widget state only. Added without a version bump, as
        # `mesh/targetSolver` was: an older case reads the default.
        'physicsPreset': EnumType(PhysicsPreset).setDefault(
            PhysicsPreset.NONE),
        # Plan 40 UXA2 (#31, F1c). The one feature angle of the project, in
        # degrees of turn from flat: an edge that turns by more than this is a
        # feature. core/facade/feature_angle.py derives the five places that
        # used to hold their own number (30 / 60 / 150 / 60 / 30) from it.
        'featureAngle': FloatType().setRange(1, 179).setDefault(30),
        'execution': {
            'mode': EnumType(ExecutionMode).setDefault(ExecutionMode.AUTO),
            'maxCpuCores': IntType().setLowLimit(0).setDefault(0),
            'maxMemoryBytes': IntType().setLowLimit(0).setDefault(0),
            'allowDistributed': BoolType(False),
            'preferredBackend': TextType().setDefault('local'),
            # Plan 26 WP9.2. Snappy's refinement is decomposition-sensitive:
            # where the partition cuts fall relative to the refined region
            # changes the mesh, so this is a meshing input and it was a source
            # constant. Measured: `duct` moves +12.4% in cell count between
            # serial and 16 ranks while a 609k-cell `annulus` moves -0.04%.
            # `hierarchical` is the direct remedy -- it lets a user align the
            # cuts with the geometry instead of leaving them to the partitioner.
            'decompositionMethod': EnumType(DecompositionMethod).setDefault(
                DecompositionMethod.SCOTCH),
            # Read only by `hierarchical` and `simple`, which refuse to run
            # without their coefficients. Shipping the combo without these
            # would write a decomposeParDict that decomposePar rejects.
            # DP-594. A choice of the six orders, not free text.
            'decompositionOrder': EnumType(DecompositionOrder).setDefault(
                DecompositionOrder.XYZ),
            # Empty means "derive a balanced split from the rank count", which
            # is the only sane default: a fixed n vector would be wrong for
            # every rank count but one.
            'decompositionCells': DecompositionCellsType().setOptional()
            .setDefault(''),
            # Plan 31 (parallel.decompose_extras). The `constraints {}` block
            # of decomposeParDict. Every one of these is off or empty by
            # default and nothing is written unless one is set, so a case that
            # never opens this page gets the dictionary it always got.
            #
            # Verified live on OpenFOAM 13 (13-58ed5c2046ef) through
            # `decomposePar` on a zoned single block; see
            # openfoam/decomposition.DecompositionConstraints for the measured
            # output of each.
            #
            # A faceZone split across processors is the one that bites: the
            # castellation step creates zones for `cfdType none` and
            # `interface` surfaces, the partitioner has no reason to respect
            # them, and nothing says so until a solver refuses the case.
            'preserveFaceZones': BoolType(False),
            'preserveBaffles': BoolType(False),
            # Patch names, whitespace- or comma-separated. A text field rather
            # than a picker because the useful names are ones the user gave.
            'preservePatches': TextType().setOptional().setDefault(''),
            'preserveRefinementHistory': BoolType(False),
            # A volScalarField to weight cells by. Read MUST_READ
            # (domainDecompositionDecompose.C:144-160), so naming a field the
            # case does not carry aborts decomposePar -- measured: "cannot
            # find file <case>/0/cellWeight". Empty writes no key.
            'decompositionWeightField': TextType().setOptional().setDefault(''),
        },
        # Plan 30 WP-09 (F-23): `mesh/intent` is gone. Six fields --
        # globalTargetSize, minimumSize, maximumCells, growthRate,
        # curvaturePolicy, qualityPolicy -- were validated, serialised and
        # carried on the engine contract, and no engine read any of them:
        # Gmsh sizes from `gmsh/globalSizing` and snappy from its base grid
        # and refinement levels. `migrateDocument` drops them from saved
        # cases. What the mesh is *for* is `mesh/targetSolver`, above.
    },
    'geometryPreparation': {
        'decision': EnumType(GeometryPreparationDecision).setDefault(
            GeometryPreparationDecision.UNDECIDED),
        'geometryFingerprint': TextType().setOptional().setDefault(None),
        'acknowledgment': TextType().setOptional().setDefault(None),
        'rulesVersion': IntType().setDefault(1),
        # Category adopted by prepared patches whose name matches no known
        # category. It lives with the geometry, not with an engine: every
        # engine's publication step needs it to give patches real solver types.
        'defaultBoundaryCategory': EnumType(BoundaryCategory).setDefault(
            BoundaryCategory.WALL),
        # Plan 28 WP6. The project-wide fallback tolerance -- level 5 of the
        # five the fidelity report resolves. Zero means unset, and unset is
        # not a hidden default: with no level in force, fidelity and
        # resolution report `unrated` and the summary stays report-only.
        # Added without bumping CURRENT_CONFIGURATIONS_VERSION for the same
        # reason `mesh/targetSolver` was: the loader has no migration ladder,
        # and it fills an absent leaf from the schema.
        'qualificationToleranceM': FloatType().setLowLimit(0, True).setDefault(
            0.0),
    },
    # Plan 41 GN25b. The inputs of the automatic size field
    # (`foammesh-sizefield`). A size of 0 means "from the model length": the
    # run resolves it to hbulk = L/20, hmin = L/1000, hmax = hbulk, so the
    # defaults follow the geometry and a typed value always wins. The feature
    # angle is the project's own (`mesh/featureAngle`), not a copy.
    'sizeField': {
        'minimumSize': FloatType().setLowLimit(0).setDefault(0.0),
        'maximumSize': FloatType().setLowLimit(0).setDefault(0.0),
        'bulkSize': FloatType().setLowLimit(0).setDefault(0.0),
        'gradation': FloatType().setLowLimit(1).setDefault(1.1),
        'nodesPerTwoPi': IntType().setLowLimit(3).setDefault(20),
        'nodesPerGap': IntType().setLowLimit(0).setDefault(4),
        # Across a closed body the fluid goes round; 0 asks for none.
        'cellsAcrossBody': IntType().setLowLimit(0).setDefault(4),
        'smoothing': BoolType(True),
        'anisotropic': BoolType(False),
        # Plan 41 GN25f. Gmsh only: the saved field is the run's background
        # size field (the "Automatic" tier). Off by default so no project's
        # mesh changes until it is switched on.
        'useAsBackground': BoolType(False),
    },
    'geometry': IntKeyList(geometry),
    # Shared geometry-level interface pairing.  Both engines consume this
    # connector model; it is not an engine-specific duplicate.
    'interfacePairs': IntKeyList(interfacePair),
    # Plan 49 SR1. The authoritative region-interface and periodic relations
    # (see `surfaceRelation`). `interfacePairs` above is the legacy store the
    # meshers still read until SR4/SR5; migration converts it into this list
    # and leaves it as saved.
    'surfaceRelations': IntKeyList(surfaceRelation),
    # Plan 49 SR1. The surface-intent model's version and the structured
    # report of what opening a saved project converted, inferred or left to
    # repair (JSON, `surface_intent.conversion_report`).
    'surfaceIntent': {
        'modelVersion': IntType().setOptional().setDefault(None),
        'conversionReport': TextType().setOptional().setDefault(''),
    },
    # DP-7411. The wall names FoamMesh last wrote into the default layer
    # group. The group follows the walls only while it holds exactly these;
    # nobody types it and it is not a field of the local API.
    DEFAULT_LAYER_PATTERN_KEY: TextType().setOptional().setDefault(''),
    # DP-8118. Which refinement group FoamMesh made, with which values, and
    # what each surface was to it (JSON, `core/facade/default_walls`). A new
    # wall joins the group while nobody has changed it.
    DEFAULT_WALLS_GROUP_KEY: TextType().setOptional().setDefault(''),
    'region': IntKeyList(region),
    # FoamCAD hand-off (R10). What a loaded model said about the set-up, in
    # metres: region names and types, rotating parts' centre and axis, fan
    # and porous surfaces, symmetry, datums and the meshing facts. `document`
    # is JSON; every item in it carries ``source`` (``foamcad``, or
    # ``foammesh`` for one added here) and ``edited``,
    # and ``origin: imported`` unless ``origin`` is the item's own centre
    # (a rotating part). No speed or motion is kept here: the model does
    # not state any.
    'setupData': {
        'version': IntType().setOptional().setDefault(None),
        'document': TextType().setOptional().setDefault(''),
    },
    'gmsh': {
        # FC-E. How many dimensions this case is meshed in. It is the first
        # thing the runner reads, because it decides which `generate` call
        # runs and whether a model with no volumes is an error or the point.
        'dimensionality': {
            'mode': EnumType(GmshMeshDimension).setDefault(
                GmshMeshDimension.THREE_D),
            # The distance between the two `empty` patches. A planar case's
            # result does not depend on it, but the cell aspect ratio does,
            # so it defaults to roughly one target cell rather than to a
            # number that makes every cell a sliver.
            'thickness': FloatType().setLowLimit(0, False).setDefault(0.01),
            # The whole included angle of the wedge, in degrees. OpenFOAM's
            # own tutorials use five and its wedge transform is a small-angle
            # one; the upper limit is where the assumption stops being
            # defensible rather than where OpenFOAM refuses.
            'wedgeAngle': FloatType().setRange(0.1, 10.0).setDefault(5.0),
            'wedgeAxis': EnumType(GmshWedgeAxis).setDefault(GmshWedgeAxis.X),
            # The two faces the extrusion makes. Named so a case whose
            # section already carries a curve called `front` can move them
            # out of the way rather than colliding.
            'frontPatch': TextType().setDefault('front'),
            'backPatch': TextType().setDefault('back'),
            # DP-675. Names for the section's boundary curves, as
            # `inlet: 1; walls: 2 4`, keyed by the curve tag a first run
            # names `edge_<tag>`. Empty keeps every curve `edge_<tag>`.
            'edgeNames': TextType().setOptional().setDefault(''),
        },
        'globalSizing': {
            # DP-614 (field audit 0924 gmsh-sizing D1, D11). Unset ("Auto")
            # in a new project: the job derives the target from the prepared
            # geometry (bounding-box diagonal / 40) and the minimum as a tenth
            # of it, and the Global Sizing page is told the number. The old
            # defaults were 0.01 m and 0.001 m whatever the geometry, so the
            # derivation this comment described never ran. A project that
            # saved those numbers keeps them.
            'targetSize': FloatType().setOptional().setDefault(None)
            .setLowLimit(0, False),
            'minimumSize': FloatType().setOptional().setDefault(None)
            .setLowLimit(0, False),
            'sizeFactor': FloatType().setRange(0.001, 1000).setDefault(1.0),
            'fromCurvature': IntType().setRange(0, 50).setOptional()
            .setDefault(None),
            'fromPoints': BoolType(True),
            # Plan 48 D4 (DP-2952). Gmsh's five values; it was on/off.
            'extendFromBoundary': CodedEnumType(
                GmshSizeExtension, GMSH_SIZE_EXTENSION_CODES).setDefault(
                    GmshSizeExtension.SURFACES_AND_VOLUMES),
            # Plan 31 FC-B. The curve-discretisation floors: how few elements
            # a small circle, a short curve or a full turn may get, whatever
            # the target size says. Defaults are Gmsh 4.15.2's own, probed
            # 2026-09-06 (7, 3, 0 and off), so a case that never touches them
            # meshes exactly as it did before.
            'minimumCirclePoints': IntType().setRange(3, 200).setDefault(7),
            'minimumCurvePoints': IntType().setRange(2, 200).setDefault(3),
            # Plan 48 DP-3035. `minimumElementsPerTwoPi` was Gmsh's older name
            # for `fromCurvature`; `migrateDocument` moves a stored value.
            # Plan 30 WP12. How the size fields are combined into the one
            # background field Gmsh keeps. `Min` -- the finest request wins --
            # is what shipped and stays the default; `Max` is the Gmsh `Max`
            # field, and is what a user coarsening away from a feature needs.
            'fieldCombiner': EnumType(GmshFieldCombiner).setDefault(
                GmshFieldCombiner.MIN),
            # Plan 31 FC-C. Gmsh's barycentric subdivision,
            # `Mesh.SubdivisionAlgorithm` 3. It sits with sizing rather than
            # with cell shape because of what it MEASURED as: on a one-metre
            # box the boundary came back with the same 260 triangles and the
            # volume went from 415 tetrahedra to 1660 -- four times the cells,
            # every one still a tetrahedron. That is a refinement, not a
            # change of family, and it is the only whole-mesh refinement this
            # product can reach.
            #
            # It shares one Gmsh option with the cell shape, so the two cannot
            # both hold: the same box asked for hexahedra came back as 780
            # quadrangles and 1660 hexahedra, and asked for both it would come
            # back as tetrahedra. The run refuses the refinement in that case
            # and says which mesh it would have produced.
            'barycentricRefinement': BoolType(False),
        },
        'algorithms': {
            'surface': EnumType(GmshSurfaceAlgorithm).setDefault(
                GmshSurfaceAlgorithm.FRONTAL_DELAUNAY),
            'volume': EnumType(GmshVolumeAlgorithm).setDefault(
                GmshVolumeAlgorithm.DELAUNAY),
            'cellShape': EnumType(GmshCellShape).setDefault(
                GmshCellShape.TETRAHEDRAL),
            # Plan 30 WP12. Gmsh's recombination: quads on the surfaces and
            # the hex/prism family that follows from them. Off by default.
            # Honoured for every target (Plan 41 GN2): derive_algorithms
            # passes it through as chosen (Plan 48 DP-3010), and OpenFOAM's
            # publisher judges the mesh that was made (DP-7675).
            'recombine': BoolType(False),
            # Plan 31 CP-08 item 3. Which recombiner. The runner wrote 1
            # (blossom) and nothing could choose otherwise, while the four
            # values produce four measurably different meshes -- see
            # GmshRecombinationAlgorithm. Only consulted when 'recombine' is
            # on.
            'recombinationAlgorithm': EnumType(
                GmshRecombinationAlgorithm).setDefault(
                    GmshRecombinationAlgorithm.BLOSSOM),
            # Plan 31 FC-B. Mesh.AlgorithmSwitchOnFailure and Mesh.MaxRetries
            # from one control. Gmsh 4.15.2 defaults both on (1 and 10), so
            # this has always been happening; what was missing is that it was
            # invisible. The run manifest now names the algorithm each surface
            # was actually meshed with, read out of Gmsh's own log, so a
            # fallback shows up instead of passing for the chosen algorithm.
            'algorithmFallback': BoolType(True),
            # Plan 48 D4 (DP-2952). `Mesh.MaxRetries`, its own number: how
            # many times Gmsh retries a curve or surface left with a pending
            # mesh. It was 10 with the fallback box ticked and 0 without;
            # Gmsh's default is 10 and its floor 0. A project saved before
            # this field gets the number the box gave it (migrateDocument).
            'maxRetries': IntType().setLowLimit(0).setDefault(10),
            # Plan 31 FC-C. `gmsh.model.mesh.splitQuadrangles`, the answer to
            # a recombined mesh the OpenFOAM route refuses. Until now that
            # request was simply cleared: the user asked for recombination,
            # got a warning, and got the mesh they would have had if they had
            # never asked. With this on, the surfaces are recombined as asked
            # and the quadrangles are split back into triangles before the
            # volume pass, so the request shapes the mesh and the target
            # still gets the tetrahedra it reads.
            #
            # The ordering is measured, not chosen: splitting after the
            # volume pass leaves the pyramids recombination created, which is
            # the family the polyMesh route rejects.
            'splitQuadrangles': BoolType(False),
        },
        # Plan 31 FC-C. Structure asked for by the model rather than face by
        # face. The curve and volume controls make one named scope structured;
        # this asks Gmsh to find every volume it can structure by itself.
        # Plan 41 GN2 (T-01, G3). The Gmsh options the user set from the
        # option catalogue, as one JSON object of name: value. Every option of
        # the installed Gmsh is reachable here; a value reaches Gmsh as set,
        # after every page control, and the ledger shows what it read back.
        # Stored as text because the set of names is the build's, not the
        # schema's: a name added by a Gmsh upgrade needs no schema change.
        'options': {
            'overrides': TextType().setOptional().setDefault(''),
        },
        # Plan 41 GN6 (M-02..M-20, M-22). The size fields the user made from
        # any of Gmsh's 29 field types, as one JSON list of rows (name, type,
        # on/off, background, params).  Text for the same reason as the
        # options: the set of types and parameters is the build's, and a
        # reference from one field to another is a name, so the rows form a
        # graph the page draws.  Validated in core/gmsh/field_catalogue.py.
        'nativeFields': {
            'rows': TextType().setOptional().setDefault(''),
        },
        # Plan 41 GN9 (M-28..M-32, A-17). Embedded entities and the
        # per-entity meshing constraints, as one JSON list of rows (name,
        # kind, dim, tags, params). Text for the same reason as the size
        # fields: the kinds are Gmsh's. Validated in
        # core/gmsh/entity_controls.py.
        'entityControls': {
            'rows': TextType().setOptional().setDefault(''),
        },
        # Plan 41 GN8 (M-24..M-26). Transfinite surfaces and volumes with
        # picked corners and the triangle arrangement, and automatic
        # transfinite with its corner angle and recombine flag, as one JSON
        # list of rows (name, kind, dim, tags, corners, params). Text for the
        # same reason as the entity controls. Validated in
        # core/gmsh/structure.py.
        'structure': {
            'rows': TextType().setOptional().setDefault(''),
        },
        # Plan 41 GN7 (M-01). Sizes at points picked in the viewport, as one
        # JSON list of rows (name, point tag, position, size, on/off).  Text
        # for the same reason as the rows above; validated in
        # core/gmsh/point_sizes.py.
        'pointSizes': {
            'rows': TextType().setOptional().setDefault(''),
        },
        'structuring': {
            # `mesh.setTransfiniteAutomatic`. MEASURED on Gmsh 4.15.2
            # through the shipped runner: a one-metre box at a 0.25 m target
            # came back as 125 hexahedra behind 150 quadrilateral boundary
            # faces, where the same box meshes as 415 tetrahedra behind 260
            # triangles without it.
            #
            # The hexahedra are recombination, not structure: called with
            # `recombine=False` the same box came back as 2058 tetrahedra
            # behind 588 triangles -- structured, and not one hexahedron in
            # it. (That third reading comes from
            # plans/evidence/plan31/fcc-structured/structuring-recombine.json,
            # which meshes the fixture directly and so counts more elements
            # than the runner, whose size and algorithm options differ.)
            #
            # It succeeds per volume, not per model. MEASURED on a box beside
            # a sphere: the box came back as 125 hexahedra and the sphere as
            # 207 tetrahedra, in one mesh, with no error. The run reports how
            # many volumes went structured and does not call such a mesh
            # structured.
            'automatic': BoolType(False),
            # `Mesh.TransfiniteTri`. A three-sided transfinite face is
            # interpolated between three corners, and Gmsh has two ways to do
            # it. MEASURED on Gmsh 4.15.2: a triangle whose three sides each
            # carry nine nodes came back as 120 triangles with this off and 64
            # with it on -- 64 being 8x8, the count a structured side of eight
            # elements owes. At five nodes a side the same pair reads 28 and
            # 16, and 16 is 4x4. Off, the face is a transfinite *boundary*
            # with an unstructured interior; on, it is a structured triangle.
            #
            # It is a setting rather than the only behaviour because the
            # unstructured interior has the better element shapes near the
            # corners, and a user who asked for three sides may want either.
            'transfiniteTri': BoolType(False),
        },
        # Plan 30 WP12. An external-flow domain the app builds itself.
        # The assembly fixtures ship a `_farfield.stl` beside every model
        # because nothing here could make one, so every external case
        # depended on a file authored outside the product. The box is cut
        # against the imported solids by OCC, which needs real CAD: a
        # tessellated import is refused with that reason rather than
        # half-applied.
        'farfield': {
            'enabled': BoolType(False),
            # A multiple of the geometry's bounding-box diagonal, added on
            # every side. 2.0 puts five diagonals between opposite faces,
            # which is the usual starting point for external aerodynamics;
            # it is a multiple rather than a length so the same value suits
            # a 40 mm bracket and a 4 m wing.
            'padding': FloatType().setLowLimit(0, False).setDefault(2.0),
            # What to do with a pocket the cut leaves inside the geometry.
            # MEASURED: all six assembly fixtures are solids with internal
            # voids, so every one of them leaves one, and the finned heat
            # sink's pocket is bounded by 126 faces -- the fins. Discarding
            # is right for external flow and wrong for a case about the
            # passages, and the product used to do it without asking.
            'sealedCavities': EnumType(
                GmshSealedCavityPolicy).setDefault(
                    GmshSealedCavityPolicy.DISCARD),
            # Plan 37 UF13. The shared farfield specification: this section
            # is its one store, for every engine (see
            # `core/mesh/farfield_spec.py`). Every leaf below defaults to
            # the padded box above, so a project saved before UF13 opens as
            # the box it always meshed, with no version bump. Lengths are
            # metres; `padding` stays the box's size.
            'shape': EnumType(FarfieldShape).setDefault(FarfieldShape.BOX),
            'centreMode': EnumType(FarfieldCentreMode).setDefault(
                FarfieldCentreMode.AUTO),
            'centre': VectorComposite().setDefault(0.0, 0.0, 0.0).schema(),
            # Sphere and cylinder. Containment is checked against the model
            # before any boolean, so a radius too small is refused with the
            # radius that would fit, never clipped.
            'radius': FloatType().setLowLimit(0, False).setDefault(1.0),
            # Cylinder only: cap to cap, centred on `centre`.
            'length': FloatType().setLowLimit(0, False).setDefault(2.0),
            # Cylinder only: the direction, normalised when read; zero is
            # refused. Any direction, not just the coordinate axes.
            'axis': VectorComposite().setDefault(1.0, 0.0, 0.0).schema(),
            # DP-9111, DP-9379. The six sides of a box one by one, for a
            # ground, a longer wake or an inlet. Off is the padded box above.
            # A distance left out is the padding; a name left out is
            # `far_field_xMin` and so on. 0 puts the side on the model.
            'eachSide': BoolType(False),
            # snappy only. Off, a padded box is the base grid itself and its
            # six faces are patches; on, it is cut out as the one patch
            # `far_field`.
            'onePatch': BoolType(False),
            'sides': {
                label: {
                    'distance': FloatType().setLowLimit(0).setOptional()
                    .setDefault(None),
                    'name': TextType().setOptional(),
                    'type': EnumType(OuterSideType).setDefault(
                        OuterSideType.FAR_FIELD),
                } for label in ('xMin', 'xMax', 'yMin', 'yMax',
                                'zMin', 'zMax')
            },
        },
        'parallel': {
            # One by default, to match the default volume algorithm. Gmsh's
            # Delaunay and Frontal 3D kernels are single-threaded, so the old
            # default of four asked for threads the shipped configuration could
            # never use -- and reported nothing. Raising this is worthwhile
            # once the volume algorithm is hxt, which is the threaded one.
            # DP-8915. 0 is "nobody asked": the cores of the header decide,
            # as they did for a stored 1. A 1 a person types is one thread.
            'threads': IntType().setLowLimit(0).setDefault(0),
            # Plan 48 ST (DP-4605). Gmsh 4.15.2 with more than one thread can
            # mesh one model into a different element count each run (2047
            # against 2068 tetrahedra). Ticked, a run uses one thread in every
            # stage and repeats.
            'reproducible': BoolType(False),
            # Plan 48 D4 (DP-2952). `Mesh.MaxNumThreads1D/2D/3D`: the threads
            # for curves, surfaces and volumes. 0 is automatic -- as many as
            # Threads, which is what Gmsh's own 0 means and what every stage
            # ran on before these existed. "Reproducible" overrides all three.
            'curveThreads': IntType().setLowLimit(0).setDefault(0),
            'surfaceThreads': IntType().setLowLimit(0).setDefault(0),
            'volumeThreads': IntType().setLowLimit(0).setDefault(0),
        },
        'healing': {
            'importTolerance': FloatType().setLowLimit(0, False).setDefault(1e-6),
            # Measured: OCCSewFaces turns a closed solid into a bare face set,
            # volumes 1 -> 0, and generate(3) then produces a surface mesh with
            # no cells and no error. Off unless the user knowingly asks.
            'sewFaces': BoolType(False),
            # Measured: OCCFixDegenerated strips the degenerate seam at a
            # sphere's poles; the run puts them back (DP-9448).
            'fixDegenerated': BoolType(False),
            # Rebuilds a solid from a closed shell, and is the remedy for CAD
            # that arrives as faces rather than a solid. Measured: sewing
            # alone leaves zero volumes; sewing plus this leaves one.
            'makeSolids': BoolType(False),
            'removeDuplicateNodes': BoolType(True),
            # Two solids sharing a face import as two copies of it, and the
            # volume mesher then fails outright with "Could not recover
            # boundary mesh". Fusing them makes the interface conformal.
            'removeDuplicateFaces': BoolType(True),
            # Dihedral angle used to recover patches from a tessellated
            # surface. Only read for STL/OBJ input, which Gmsh meshes as a
            # discrete geometry rather than through the CAD importer.
            'classificationAngle': FloatType().setRange(1, 180).setDefault(40),
            # -- Plan 31 CP "geometry kernels and healing" ------------------ #
            # The four above reconfigure the OCC *importer*. These are the
            # repair pass itself and the small-entity fixes it can apply.
            # Every default below is Gmsh 4.15.2's own measured default
            # (probed 2026-09-06), so a case that never asks for healing
            # meshes exactly as it did before this group existed.
            #
            # `gmsh.model.occ.healShapes` run explicitly after import, on
            # everything imported. Off by default: a repair pass that starts
            # running on cases that never asked for it changes results with
            # no way for the user to tell. Which repairs it performs are the
            # ones ticked above and below -- sewing, degenerate edges, solid
            # reconstruction, small edges, small faces -- so the pass never
            # does anything the user has not asked for on this page.
            'healShapes': BoolType(False),
            # `Geometry.OCCFixSmallEdges` / `.OCCFixSmallFaces`. Gmsh default
            # 0 for both. They are the classic dirty-STEP remedy: slivers
            # left by a translation that the mesher would otherwise have to
            # resolve, dragging the whole element size down to their length.
            'fixSmallEdges': BoolType(False),
            'fixSmallFaces': BoolType(False),
            # `Geometry.OCCAutoFix`. Gmsh default 1: the importer repairs a
            # shape OCC reports as invalid. Exposed so it can be turned OFF,
            # which is the only way to see what the CAD actually contains
            # when a repaired import is meshing wrongly.
            'autoFix': BoolType(True),
            # `Geometry.OCCUnionUnify`. Gmsh default 1: after a boolean, the
            # faces that came from one original face are unified back into
            # one. Off leaves the fragments, which is what a user wants when
            # the farfield cut has split a patch that must stay whole.
            'unionUnify': BoolType(True),
            # `Geometry.ToleranceBoolean`. Gmsh default 0, which means "use
            # the kernel's own". This application runs booleans -- the
            # farfield cut and the duplicate-face fuse -- so a dirty import
            # whose cut fails has a knob here rather than nowhere.
            'booleanTolerance': FloatType().setLowLimit(0, True).setDefault(0.0),
            # `Geometry.OCCScaling`. Gmsh default 1. A uniform factor applied
            # to the imported shape. `Geometry.OCCTargetUnit` handles CAD
            # that declares its unit; this handles CAD that does not, or
            # declares the wrong one.
            'importScaling': FloatType().setLowLimit(0, False).setDefault(1.0),
            # `Geometry.OCCImportLabels`. Gmsh default 1: STEP/BREP entity
            # names and colours are read in. Patch identity in this
            # application is built from them, so the default stays on; off is
            # the remedy for CAD whose labels collide.
            # Plan 48 D4 (DP-2952): Gmsh's three values; it was on/off.
            'importLabels': CodedEnumType(
                GmshImportLabels, GMSH_IMPORT_LABEL_CODES).setDefault(
                    GmshImportLabels.ON),
            # `Geometry.OCCParallel`. Gmsh default 0. Speed only: it lets OCC
            # thread its boolean and import work. It changes how long the
            # import takes, not what it produces.
            'occParallel': BoolType(False),
        },
        'optimization': {
            'optimize': BoolType(True),
            # Plan 30 WP12. `Mesh.OptimizeNetgen` is a boolean -- Gmsh runs its
            # own Netgen pass at the end of generate() when it is set. The
            # runner used to write the *pass count* into it, so asking for
            # three passes and asking for one set the same option to a
            # different truthy number and the pass loop then ran on top of it.
            # This is the boolean; `netgenPasses` below is the single pass
            # control, and it drives the explicit optimize('Netgen') loop.
            'netgen': BoolType(True),
            # DP-8311. One, where it was three. MEASURED (Gmsh 4.15.2, OpenFOAM
            # 13, 11 shapes and settings, 47,000 to 233,000 cells): the first
            # pass takes the last cells above 70 degrees out of a box with
            # layers (75.8 to 66.9) and mean non-orthogonality from 18.6 to
            # 13.8 with HXT; a second and a third move no mean by more than
            # 1 % and the worst angle by 2.3 degrees at most (up or down), for
            # up to 26 s, and checkMesh passes either way.
            'netgenPasses': IntType().setRange(0, 10).setDefault(1),
            # `Mesh.Smoothing`: Laplacian smoothing steps applied to the
            # surface mesh. Gmsh's own default is 1.
            'smoothing': IntType().setRange(0, 100).setDefault(1),
            # `Mesh.OptimizeThreshold`: elements whose quality is below this
            # are the ones the optimiser tries to repair. Gmsh's default 0.3.
            'optimizeThreshold': FloatType().setRange(0, 1).setDefault(0.3),
            # `Mesh.HighOrderOptimize`: 0 none, 1 optimisation, 2 elastic+opt,
            # 3 elastic, 4 fast curving. Only read when the element order is 2,
            # which only the SU2 route allows.
            'highOrderOptimize': IntType().setRange(0, 4).setDefault(0),
            # Plan 31 FC-D. Gmsh's two repair optimisers, UntangleMeshGeometry
            # and Relocate3D, run together as one pass and only when the mesh
            # has already failed the quality limit -- which is the one moment
            # they have anything to do. Off by default: they move nodes on a
            # mesh the user has not been shown yet, and a mesh that passes
            # should not be quietly altered. Straight-sided meshes only; the
            # runner declines on a raised mesh and says why.
            'repairPoorElements': BoolType(False),
            'qualityType': EnumType(GmshQualityMeasure).setDefault(
                GmshQualityMeasure.SICN),
            'minQuality': FloatType().setRange(0, 1).setDefault(0.1),
            # Plan 26 WP1.1. The gate used to compare the single worst element
            # against minQuality, so three bad elements out of 141,486 read
            # exactly like thirty thousand and the mesh was discarded either
            # way. These say how much of the distribution may sit below the
            # limit before the mesh is refused. DP-7376: a limit still at these
            # starting values lowers the level of the mesh and refuses nothing.
            'allowedFraction': FloatType().setRange(0, 1).setDefault(0.0),
            'allowedCount': IntType().setLowLimit(0, True).setDefault(0),
            # Below this the mesh is invalid whatever the allowance says: a
            # non-positive quality is an inverted or zero-volume element and no
            # user may accept one. Not the same control as minQuality.
            'hardFloor': FloatType().setRange(0, 1).setDefault(0.0),
            # Plan 41 GN14. Further measures, each judged on its own limit and
            # allowance beside the one above. A JSON list of the same
            # `{measure, minQuality, allowedFraction, allowedCount,
            # hardFloor}` blocks; the Generate mesh page edits it as a table.
            'extraLimits': TextType().setOptional().setDefault(''),
        },
        'boundaryLayers': {
            # R118. Gmsh grows layers by extruding boundary surfaces and
            # rebuilding the core volume from the result. Restricting it to a
            # subset used to leave the surface loop open, so this was global;
            # the runner now deletes each un-extruded surface and rebuilds it
            # from the extrusion's inner rim, MEASURED closed on a live duct.
            # Plan 33 section 1.1. Empty used to mean every boundary
            # surface, so a case that named nothing grew prisms across its
            # inlet and outlet planes. The surfaces are now named beside
            # `patchMode`, which says whether this list is the answer or
            # whether the run is to read every eligible wall off the
            # geometry it imports. A case saved without the choice is given
            # one by `migrateDocument` below.
            # Optional with an empty default, because a bare TextType() is
            # REQUIRED: every case carrying the default then failed
            # revalidation, which is the path undo/redo, reopen and
            # delta-commit all take (38 suite failures, one cause).
            'patches': TextType().setOptional().setDefault(''),
            # Plan 40 UXA1 (U1): a new case grows layers on every eligible
            # wall; a saved case keeps what it had (migrateDocument).
            'patchMode': EnumType(GmshLayerPatchMode).setDefault(
                GmshLayerPatchMode.ALL_ELIGIBLE_WALLS),
            'enabled': BoolType(True),
            'mode': EnumType(GmshLayerMode).setDefault(GmshLayerMode.FIRST_AND_RATIO),
            # Unset: the first layer comes from the Mesh size choice
            # (core/sizing/derive.py). A saved 0.0006 stays typed.
            'firstHeight': FloatType().setOptional().setLowLimit(0, False)
            .setHighLimit(1000).setDefault(None),
            'ratio': FloatType().setRange(1.0, 5.0).setDefault(1.2),
            'layerCount': IntType().setRange(1, 100).setDefault(3),
            'totalThickness': FloatType().setLowLimit(0, False).setDefault(0.002),
            'quads': BoolType(True),
            # Plan 41 GN10 (M-34). Each layer divided into this many
            # elements (`extrudeBoundaryLayer`'s numElements per layer).
            'elementsPerLayer': IntType().setRange(1, 20).setDefault(1),
            # Plan 41 GN10 (M-34). One stack per patch, as a JSON list of
            # rows (patch, mode, layerCount, firstHeight, ratio,
            # totalThickness, elementsPerLayer, quads, enabled); a value a
            # row leaves out is the one above. Validated in
            # core/gmsh/layers.py.
            'stacks': TextType().setOptional().setDefault(''),
        },
        # Plan 29 WP8, corrected by CP-01. Element order is an exporter-facing
        # choice, not a mesher preference: Gmsh meshes at 1 or 2, and both
        # export adapters read first-order only -- OpenFOAM because
        # `gmshToFoam` and the polyMesh publisher take MSH 2.2, SU2 because
        # this application's own reader holds the linear VTK type codes. So
        # the derivation clamps the order to 1 on *both* named routes and says
        # why; the one route that permits 2 is the native run with no target
        # chosen. This comment said the opposite until 6 September 2026.
        # See MESHER_ELEMENT_ORDERS / EXPORTER_ELEMENT_ORDERS in
        # core/gmsh/plan_derivation.py.
        'output': {
            # DP-2699, DP-3006: 1-10, the orders Set order reaches on the Generate page
            # (MESHER_ELEMENT_ORDERS).
            'elementOrder': IntType().setRange(1, 10).setDefault(1),
            # Serendipity elements: eight nodes on a hex face rather than
            # nine. Read only when the order is 2.
            'secondOrderIncomplete': BoolType(False),
            # `Mesh.SecondOrderLinear`. Plan 31 FC-D. Where the midside nodes
            # go: off, Gmsh projects them onto the CAD surface, which is the
            # point of a second-order mesh and also what tangles it on a
            # tightly curved boundary; on, they are interpolated onto the
            # straight edge and the element cannot invert. MEASURED on
            # test_cases/_geometry/cad/torus.step, the one live control of the
            # three high-order knobs the ledger asked for.
            'secondOrderLinear': BoolType(False),
            # Plan 31 FC-D. Reverse Cuthill-McKee over the mesh nodes, run
            # once after meshing and before the file is written, so the nodes
            # a cell joins carry numbers close together and the matrix a
            # solver assembles is narrower. SU2 route only, and MEASURED so:
            # one sphere renumbered and written three ways gave a widest
            # node-number spread of 129 in the .su2 and in MSH 4.1 against
            # 458 unrenumbered -- and 458 in MSH 2.2, because that writer
            # indexes nodes in storage order and discards the new numbers.
            # Off by default: it changes every node number in the file, and a
            # mesh whose numbering is stable between runs is easier to diff.
            'renumber': BoolType(False),
            # DP-1471. Which of Gmsh 4.15.2's three renumbering methods the
            # export-time renumber runs; read only when 'renumber' is on.
            'renumberMethod': EnumType(GmshRenumberMethod).setDefault(
                GmshRenumberMethod.RCMK),
        },
        'sizeFields': IntKeyList(gmshSizeField),
        'surfaceSizes': IntKeyList(gmshSurfaceSize),
        'curveControls': IntKeyList(gmshCurveControl),
        'volumeControls': IntKeyList(gmshVolumeControl),
        'periodicPairs': IntKeyList(gmshPeriodicPair),
    },
    # Plan 31. The per-surface options snappyHexMesh reads out of each
    # `geometry` entry, plus the closed-surface declaration. Case-wide on
    # purpose: they describe how the *staged* geometry is searched, and the
    # staging step writes one tri-surface per artifact with one set of import
    # units, so a per-surface control here would be five copies of the same
    # answer. Every leaf is either "as imported" or None, and the writer only
    # emits a key the user actually set, so a project that never opens this
    # page writes byte-for-byte the geometry block it wrote before.
    'snappyGeometry': {
        'triSurfaceDeclaration': EnumType(TriSurfaceDeclaration).setDefault(
            TriSurfaceDeclaration.AS_IMPORTED),
        # MEASURED on OpenFOAM 13, triSurfaceSearch.C:154. Dimensionless
        # perturbation tolerance for the intersection octree; the default is
        # indexedOctree::perturbTol(). Raising it is the documented remedy for
        # a gappy surface (`annotated/snappyHexMeshDict`: "non-default
        # tolerance on intersections").
        'tolerance': FloatType().setLowLimit(0, False).setOptional().setDefault(
            None),
        # MEASURED on OpenFOAM 13, triSurfaceSearch.C:160; default 10
        # (triSurfaceSearch.C:150). The annotated dictionary says to decrease
        # it "only in case of memory limitations", hence no default of ours.
        'maxTreeDepth': IntType().setRange(1, 20).setOptional().setDefault(None),
        # MEASURED on OpenFOAM 13, triSurface_searchableSurface.C:359.
        # Triangles below this quality are ignored when surface normals are
        # calculated. v13 only applies it when the value is > 0.
        'minQuality': FloatType().setRange(0, 1).setOptional().setDefault(None),
        # MEASURED on OpenFOAM 13, triSurface_searchableSurface.C:347.
        # FoamMesh stages geometry in metres, so this should normally stay
        # unset -- it is here for a surface file that reached the case in
        # other units, which is the case v13 documents ("CAD geometries are
        # often done in millimeters").
        'scale': FloatType().setLowLimit(0, False).setOptional().setDefault(None),
        # MEASURED on OpenFOAM 13, withGaps_searchableSurface.C:197,200. A
        # `withGaps` surface wraps another one and reports a gap narrower than
        # `gap` as closed, so snappy stops threading cells through a louvre or
        # a door seal. Off by default: it doubles the intersection tests.
        'gapDetection': BoolType(False),
        'gapWidth': FloatType().setLowLimit(0, False).setDefault(0.0001),
    },
    'baseGrid': {
        # Plan 40 UXA3 (#42). A new case divides the block by a target cell
        # size (Auto: bounding-box diagonal / 40) instead of 10 x 10 x 10.
        # A saved case keeps its stored mode: `migrateDocument` writes
        # `counts` into a 1.1.0 document that holds no mode.
        'sizingMode': EnumType(BaseGridSizingMode).setDefault(
            BaseGridSizingMode.TARGET_SIZE),
        # DP-669 (DP-587 left it). Unset ("Auto") in a new project: the
        # block is divided at its bounding-box diagonal / 40, as the Gmsh
        # global size is (DP-614). The old 1 m default wrote one cell across
        # a 0.3 m part. A project that saved a number keeps it.
        'targetCellSize': FloatType().setOptional().setDefault(None)
        .setLowLimit(0, False),
        'numCellsX': IntType().setLowLimit(1).setDefault(10),
        'numCellsY': IntType().setLowLimit(1).setDefault(10),
        'numCellsZ': IntType().setLowLimit(1).setDefault(10),
        'boundingHex6': IntType().setOptional().setDefault(None),
        # blockMeshDict's ``scale``. Plan 37 #9: held at 1. The geometry is
        # converted to metres when it is imported (Geometry > Import unit), so
        # the vertices -- derived from it, or typed in its frame -- are metres
        # already, and blockMesh multiplying them by anything else moved and
        # resized the block off the geometry. Kept so a project that saved
        # another value still opens; the writer reports it and writes 1.
        'scale': FloatType().setLowLimit(0, False).setDefault(1),
        # R167. How far the derived background block stands off the geometry,
        # as a fraction of the geometry's largest span, applied to all six
        # faces. The page warns that a flush block splits every surface that
        # touches it between the patch you named and the leftover background
        # patch, and then offered nothing to act on: the span was six
        # read-only labels and the only remedy on the page was to model a
        # bounding Hex6 by hand. Zero is the block the page has always
        # derived -- except, Plan 50 IP26 (DP-6425), in target-size mode
        # round closed geometry, where the writer keeps one base cell of
        # clear space (`CaseBuilder.default_clearance`); open surfaces keep
        # the flush block their open ends rely on.
        'standoff': FloatType().setLowLimit(0).setDefault(0),
        # Plan 58. Where the target cell size holds and how the cells grow
        # outside it (`core/mesh/fine_zone.py`). A blank From or To follows
        # the geometry; blank levels are chosen by the writer. With a method
        # picked, the three ``grading`` ratios below are not used.
        'fineZone': {
            'method': EnumType(FineZoneMethod).setDefault(FineZoneMethod.NONE),
            'from': {axis: FloatType().setOptional().setDefault(None)
                     for axis in 'xyz'},
            'to': {axis: FloatType().setOptional().setDefault(None)
                   for axis in 'xyz'},
            'levels': IntType().setRange(1, 10).setOptional().setDefault(None),
            'axes': {axis: BoolType(True) for axis in 'xyz'},
            'growthBefore': {axis: _growth() for axis in 'xyz'},
            'growthAfter': {axis: _growth() for axis in 'xyz'},
        },
        # Per-axis ``simpleGrading``.  One means uniform, which is what the
        # background block was hard-coded to before these existed. Plan 37
        # UF12: the ratio is the largest cell over the smallest, so it is
        # never below one, and ``gradingFine`` says which side the small
        # cells go on (see `GradingFine`).
        'grading': {
            'x': FloatType().setLowLimit(1).setDefault(1),
            'y': FloatType().setLowLimit(1).setDefault(1),
            'z': FloatType().setLowLimit(1).setDefault(1),
        },
        'gradingFine': {
            'x': EnumType(GradingFine).setDefault(GradingFine.START),
            'y': EnumType(GradingFine).setDefault(GradingFine.START),
            'z': EnumType(GradingFine).setDefault(GradingFine.START),
        },
        # Plan 37 UF12. What the grading migration changed on screen in this
        # project, said once and cleared when the user dismisses it. Empty
        # when nothing was changed -- including every project that never
        # graded anything.
        'gradingNotice': TextType().setOptional(),
        # The ``type`` given to each face of the background block.  snappy
        # keeps these patches for whatever the geometry does not cover, so a
        # domain that is a wind tunnel wall or a symmetry plane needs to say so
        # here -- it cannot be fixed afterwards without remeshing.
        'boundaryTypes': {
            'xMin': EnumType(BoundaryPatchType).setDefault(BoundaryPatchType.PATCH),
            'xMax': EnumType(BoundaryPatchType).setDefault(BoundaryPatchType.PATCH),
            'yMin': EnumType(BoundaryPatchType).setDefault(BoundaryPatchType.PATCH),
            'yMax': EnumType(BoundaryPatchType).setDefault(BoundaryPatchType.PATCH),
            'zMin': EnumType(BoundaryPatchType).setDefault(BoundaryPatchType.PATCH),
            'zMax': EnumType(BoundaryPatchType).setDefault(BoundaryPatchType.PATCH),
        },
        # Plan 31 CP-07 item 3. ``xMin``..``zMax`` are labels this product
        # invented for the sides of a box it derived; they are not a user's
        # inlet. Naming one makes the ownership explicit, and the name and the
        # category travel together to the group manifest so a report can say
        # which of the two it is looking at instead of presenting a generated
        # label as an intended category.
        'boundaryNames': {
            'xMin': TextType().setOptional(), 'xMax': TextType().setOptional(),
            'yMin': TextType().setOptional(), 'yMax': TextType().setOptional(),
            'zMin': TextType().setOptional(), 'zMax': TextType().setOptional(),
        },
        'boundaryCategories': {
            'xMin': EnumType(BoundaryCategory).setDefault(
                BoundaryCategory.UNCLASSIFIED),
            'xMax': EnumType(BoundaryCategory).setDefault(
                BoundaryCategory.UNCLASSIFIED),
            'yMin': EnumType(BoundaryCategory).setDefault(
                BoundaryCategory.UNCLASSIFIED),
            'yMax': EnumType(BoundaryCategory).setDefault(
                BoundaryCategory.UNCLASSIFIED),
            'zMin': EnumType(BoundaryCategory).setDefault(
                BoundaryCategory.UNCLASSIFIED),
            'zMax': EnumType(BoundaryCategory).setDefault(
                BoundaryCategory.UNCLASSIFIED),
        },
        # Plan 31 CP-07 items 1 and 2: the background domain's own topology,
        # authored rather than derived. Empty means the derived single box,
        # which is what every existing project has.
        'vertices': IntKeyList(backgroundVertex),
        'blocks': IntKeyList(backgroundBlock),
        'edges': IntKeyList(backgroundEdge),
        'patches': IntKeyList(backgroundPatch),
        'mergePairs': IntKeyList(backgroundMergePair),
    },
    'castellation': {
        'nCellsBetweenLevels': IntType().setDefault(3).setLowLimit(1),
        'resolveFeatureAngle': FloatType().setRange(0, 180).setDefault(30),
        # Plan 40 UXA2. Whether the case has had its default "walls"
        # refinement group, made once so a group the user removes stays
        # removed. The mesher never reads it.
        'defaulted': BoolType(False),
        # Plan 50 IP3 (DP-6231): 2,000,000,000 (resource_budget.SAFE_MAX_CELLS)
        # means "from memory": the writer derives the limit from free RAM
        # (CaseBuilder._cell_limits). Any other value is written as typed.
        'maxGlobalCells': IntType().setLowLimit(1).setDefault('2000000000'),
        'maxLocalCells': IntType().setLowLimit(1).setDefault('1e7'),
        'minRefinementCells': IntType().setLowLimit(0).setDefault(0),
        'maxLoadUnbalance': FloatType().setRange(0, 1).setDefault('0.5'),
        'allowFreeStandingZoneFaces': BoolType(True),
        # Extra refinement in gaps, as an increment on the surface level.
        # Foundation 13 reads ``gapLevelIncrement`` in castellatedMeshControls;
        # the per-surface ``gapLevel`` triple of the ESI releases is not read
        # and is deliberately absent.
        'gapLevelIncrement': IntType().setLowLimit(0).setOptional().setDefault(None),
        'planarAngle': FloatType().setRange(0, 180).setOptional().setDefault(None),
        # C31-08. ``meshRefinement.C:1142`` reads this Switch out of
        # castellatedMeshControls, defaulting to true, and hands it to
        # ``refinementSurfaces::setMinLevelFields``: it decides whether a span
        # region's refinement is allowed to extend past the span itself.
        # DEFAULT leaves the key out and keeps OpenFOAM's own default.
        'extendedRefinementSpan': EnumType(OptionalToggle).setDefault(
            OptionalToggle.DEFAULT),
        'useTopologicalSnapDetection': EnumType(OptionalToggle).setDefault(
            OptionalToggle.DEFAULT),
        'handleSnapProblems': EnumType(OptionalToggle).setDefault(
            OptionalToggle.DEFAULT),
        'refinementSurfaces': IntKeyList(surfaceRefinement),
        'refinementVolumes': IntKeyList(volumeRefinement),
        # C31-11. The ``levels`` ramp of the ``features`` entries. Empty means
        # every feature file keeps the single ``level`` the writer has always
        # emitted. See ``featureBand``.
        'featureBands': IntKeyList(featureBand),
        # DP-586 (field audit 0924 snappy-front D13). The ``levels`` ramp of a
        # distance-mode volume group, one row per ``(distance level)`` band
        # named by the group it belongs to -- the same shape as
        # ``featureBands`` and top level for the same reason: the nested
        # ``refinementVolumes/<id>/bands`` list has no facade operation, so
        # no workflow page could author it.
        'volumeBands': IntKeyList(featureBand),
        # Plan 37 UF16. Authored on Domain & regions beside the seeds, but
        # read at castellation: editing one stales the castellated mesh, not
        # the background grid. Empty writes nothing and hashes nothing.
        'excludePoints': IntKeyList(excludePoint),
    },
    'snap': {
        # DP-6076. 3 is OpenFOAM 13's own default (snappyHexMeshDict.cfg) and
        # what every reference case under test_cases/snappyhexmesh sets. At 0
        # (inherited, never measured) the patch points are projected straight
        # off the castellated staircase, so on a curved interface a hex keeps
        # two faces on the surface, one of them a sliver. Inside the whole
        # mesh that face sits between two cells and its skewness is < 1; once
        # splitMeshRegions makes it a region's boundary, checkMesh -region
        # measures it from one cell and fails it (CHT tube: 5.0 / 5.8 / 5.6
        # on 84 / 124 / 188 faces). At 3 the same case gives 2.1 / 2.1 / 2.2
        # and "Mesh OK." in all three regions, at the same cell count.
        'nSmoothPatch': IntType().setLowLimit(0).setDefault(3),
        # ``nSmoothInternal`` is not read by OpenFOAM Foundation 13 snapControls
        # and was removed rather than shown as a control with no effect.
        'nSolveIter': IntType().setLowLimit(0).setDefault(30),
        'nRelaxIter': IntType().setLowLimit(0).setDefault(5),
        'nFeatureSnapIter': IntType().setLowLimit(0).setDefault(15),
        # DP-5712. One choice, written as the two snapControls switches with
        # at most one true. `migrateDocument` reads the two switches (F-41)
        # and the older `featureSnapType` enum a project was saved with.
        'featureSnapping': EnumType(FeatureSnapping).setDefault(
            FeatureSnapping.EXPLICIT),
        # Read by the explicit snapper only, and only where regions or zones
        # meet; the writer writes it false anywhere else.
        'multiRegionFeatureSnap': BoolType(False),
        # C31-11. ``snapParameters.C:44-46`` reads this Switch out of
        # snapControls with ``lookupOrDefault(..., true)`` and
        # ``snappySnapDriver.C:2647,2664`` uses it to pull points onto a
        # surface that is near them but not the one they were assigned to --
        # which is what keeps two walls a fraction of a cell apart from
        # collapsing into each other. DEFAULT leaves the key out.
        'detectNearSurfacesSnap': EnumType(OptionalToggle).setDefault(
            OptionalToggle.DEFAULT),
        'tolerance': FloatType().setLowLimit(0, False).setDefault(3),
    },
    'addLayers': {
        # Plan 29 WP7.3. Layer thickness is per group, not per case: the six
        # keys that used to sit here commented out live in the ``layer``
        # schema above, which the layer group editor reads and writes.
        'layers': IntKeyList(layer),
        # Plan 37 UF2 (DP-1028). Whether the case has already been given its
        # "Walls" layer group by the snappy layers page. The page defaults a
        # group once per case; without a record of that, deleting the last
        # group left an empty list the next refresh filled again. Not a mesh
        # input: nothing the writer reads, so writing it stales nothing.
        'defaulted': BoolType(False),
        # Plan 50 IP27 (SN-9, DP-6390). An optional case-wide first-layer
        # height. Off (`relative`) the groups' own values are written, as
        # before; on, every growing group is written with these four.
        'firstLayerMode': EnumType(FirstLayerMode).setDefault(
            FirstLayerMode.RELATIVE),
        'firstLayerHeight': FloatType().setLowLimit(0, False).setDefault(
            0.001),
        'firstLayerExpansionRatio': FloatType().setLowLimit(0, False)
        .setDefault(1.2),
        'firstLayerCount': IntType().setLowLimit(1).setDefault(5),
        'nGrow': IntType().setLowLimit(0).setDefault(0),
        # Plan 40 U1 (DEF, 2026-10-11). The six layer defaults below marked
        # "U1" were measured on the footer-only defaults walks (layer stage
        # rerun on the walk's own snapped meshes, OpenFOAM 13): the old
        # 60 / 0.3 / 90 / 1 / 10 / default gave 86.6 % on the duct and 60.1 %
        # on the heat-sink body; these give 96.8 % and 96.5 %, with pipe
        # 98.9, elbow 97.9, expansion 97.9, max non-orthogonality <= 65 and
        # plain checkMesh "Mesh OK" on all five. A saved case keeps what it
        # stored (`migrateDocument` writes the old values into a document
        # that holds none), so no existing project changes mesh.
        # U1: 100 is OpenFOAM 13's own default (snappyHexMeshDict.cfg); 60
        # stopped layers at every rim the duct and the fins turn through.
        'featureAngle': FloatType().setRange(0, 180).setDefault(100),
        # v13 medialAxisMeshMover defaults this to featureAngle/2; carrying it
        # explicitly matches the Foundation tutorials, which all set it.
        'slipFeatureAngle': FloatType().setRange(0, 180).setDefault(30),
        'maxFaceThicknessRatio': FloatType().setRange(0, 1).setDefault(0.5),
        # U1: three passes smooth the normals round the fin tips, so fewer
        # faces are refused for a bad extrusion direction.
        'nSmoothSurfaceNormals': IntType().setLowLimit(0).setDefault(3),
        'nSmoothThickness': IntType().setLowLimit(0).setDefault(10),
        # OpenFOAM 13's medialAxisMeshMover reads this through
        # ``lookupBackwardsCompatible({"minMedialAxisAngle",
        # "minMedianAxisAngle"})`` -- canonical spelling first, the old
        # misspelling kept only for compatibility. Plan 30 F-18: the
        # schema carried the misspelling, so every project and every
        # dictionary FoamMesh wrote spelled it the way the release
        # merely tolerates. ``migrateDocument`` renames it on load.
        # DP-9162: 100, not U1's 130, at which none of the proposed layers grew
        # on a plain pipe. 90 grows them too but loses more of them on a tee.
        'minMedialAxisAngle': FloatType().setRange(0, 180).setDefault(100),
        # U1: 0.6 is OpenFOAM 13's own default; 0.3 collapsed the layer in
        # the gaps between fins and in the duct corners.
        'maxThicknessToMedialRatio': FloatType().setRange(0, 1).setDefault(0.6),
        'nSmoothNormals': IntType().setLowLimit(0).setDefault(3),
        # U1: twenty relaxation passes before a face is given up.
        'nRelaxIter': IntType().setLowLimit(0).setDefault(20),
        'nBufferCellsNoExtrude': IntType().setLowLimit(0).setDefault(0),
        # DP-9129. With 0 iterations the layer stage writes no mesh.
        'nLayerIter': IntType().setLowLimit(1).setDefault(50),
        'nRelaxedIter': IntType().setLowLimit(0).setDefault(20),
        # The medial-axis mover's own iteration and smoothing limits.  Left
        # unset they keep OpenFOAM's defaults; a layer run that stalls on a
        # thin feature is usually short of nMedialAxisIter.
        'nMedialAxisIter': IntType().setLowLimit(0).setOptional().setDefault(None),
        'nSmoothDisplacement': IntType().setLowLimit(0).setOptional().setDefault(None),
        # U1: on, a face whose neighbours all extrude is extruded with them
        # instead of being left an island; on the heat-sink body this alone
        # took coverage from 85.0 to 91.3 % (with the five values above).
        'detectExtrusionIsland': EnumType(OptionalToggle).setDefault(
            OptionalToggle.ON),
        'additionalReporting': EnumType(OptionalToggle).setDefault(
            OptionalToggle.DEFAULT),
        # Plan 37 UF15. How far a face merged over one cell's layer faces may
        # bend. OpenFOAM 13 reads it with ``lookupOrDefault("concaveAngle",
        # unitDegrees, 90)`` (layerParameters.C:129-131); unset keeps that 90.
        # This is the addLayersControls key, not the ESI snapControls one of
        # the same name that the ``snap`` block above rightly lacks.
        'concaveAngle': FloatType().setRange(0, 180).setOptional()
        .setDefault(None),
        # Plan 37 UF15. Whether layer addition merges the faces a cell has on
        # one patch. Three states because v13 reads three
        # (layerParameters.C:117-126): absent merges only on patches that are
        # being given layers, true merges everywhere, false nowhere.
        # DP-8160: OFF. The snap stage has merged the flat faces already, so
        # what is left to merge here, up to ``featureAngle`` (100), is the
        # faces round an edge or a corner: a plain box lost its 8 corners.
        'mergeFaces': EnumType(OptionalToggle).setDefault(
            OptionalToggle.OFF),
        # ``nOuterIter`` is an ESI key; Foundation 13 does not read it, so
        # there is no control for it here.
        'meshShrinker': EnumType(MeshShrinker).setDefault(
            MeshShrinker.MEDIAL_AXIS),
    },
    # DP-597 (field audit 0924 snappy-back D6). Every threshold took any
    # number: a non-orthogonality of 200 degrees and an error reduction of
    # 1.0275 were saved and written. The ranges are the quantities' own: an
    # angle between face normals is 0-180 (180 switches the check off), a
    # twist is a cosine, a determinant is 1 for a hex, a face weight is at
    # most one half, a volume ratio at most one, and ``errorReduction`` scales
    # a displacement back each iteration, so it lies strictly between 0 and
    # 1. The skewness limits stay open: a value of 0 or less is how
    # ``motionSmootherAlgoCheck`` is told to skip that check.
    'meshQuality': {
        'maxNonOrtho': FloatType().setRange(0, 180).setDefault(65),
        'maxBoundarySkewness': FloatType().setDefault(20),
        'maxInternalSkewness': FloatType().setDefault(4),
        'maxConcave': FloatType().setRange(0, 180).setDefault(80),
        'minVol': FloatType().setDefault('-1e30'),
        'minTetQuality': FloatType().setDefault('1e-15'),
        'minVolCollapseRatio': FloatType().setDefault(-1),
        'minArea': FloatType().setDefault(-1),
        'minTwist': FloatType().setRange(-1, 1).setDefault(0.02),
        'minDeterminant': FloatType().setHighLimit(1).setDefault(0.001),
        'minFaceWeight': FloatType().setHighLimit(0.5).setDefault(0.05),
        'minVolRatio': FloatType().setHighLimit(1).setDefault(0.01),
        'nSmoothScale': IntType().setLowLimit(0).setDefault(4),
        'errorReduction': FloatType().setLowLimit(0, False)
        .setHighLimit(1, False).setDefault(0.75),
        # Plan 37 UF15, correcting DP-213. OpenFOAM 13 does read this:
        # ``meshCheck::checkMesh`` (src/meshCheck/checkMesh.C:78-83) looks it
        # up only when it is present and otherwise skips the check, and
        # polyMeshCheckQuality.C:1734 aborts the run on a value outside
        # [0, 1]. Unset, it is not written and the check stays off, which is
        # what every existing project has.
        'minFaceFlatness': FloatType().setRange(0, 1).setOptional()
        .setDefault(None),
        'mergeTolerance': FloatType().setLowLimit(0, False).setDefault(1e-6),
        # The thresholds snappy falls back to while adding layers, when the
        # strict ones cannot be met.  Only maxNonOrtho has ever been written;
        # the rest stay unset so an existing case keeps the mesh it had, and
        # each one that is set is written beside it.
        'relaxed': {
            # DP-597: the same ranges as the strict thresholds above.
            'maxNonOrtho': FloatType().setRange(0, 180).setDefault(75),
            'maxBoundarySkewness': FloatType().setOptional().setDefault(None),
            'maxInternalSkewness': FloatType().setOptional().setDefault(None),
            'maxConcave': FloatType().setRange(0, 180).setOptional()
            .setDefault(None),
            'minVol': FloatType().setOptional().setDefault(None),
            'minTetQuality': FloatType().setOptional().setDefault(None),
            'minVolCollapseRatio': FloatType().setOptional().setDefault(None),
            'minArea': FloatType().setOptional().setDefault(None),
            'minTwist': FloatType().setRange(-1, 1).setOptional()
            .setDefault(None),
            'minDeterminant': FloatType().setHighLimit(1).setOptional()
            .setDefault(None),
            'minFaceWeight': FloatType().setHighLimit(0.5).setOptional()
            .setDefault(None),
            'minVolRatio': FloatType().setHighLimit(1).setOptional()
            .setDefault(None),
            # Plan 37 UF15. Unlike every limit above, this one is not
            # inherited from the strict block: checkMesh.C:78-83 asks
            # ``dict.found("minFaceFlatness")`` without recursion, so a relaxed
            # block without its own value runs no flatness check at all.
            'minFaceFlatness': FloatType().setRange(0, 1).setOptional()
            .setDefault(None),
        }
    },
    # Plan 31 (checkmesh.thresholds_and_region + checkmesh.write_surfaces).
    # How the mesh is *judged*, which is not the same thing as the limits the
    # mesher was given. `meshQuality` above is snappyHexMesh's own
    # meshQualityControls; this block is checkMesh's command line. The two
    # were conflated on the QA page for as long as the page has existed, and
    # `userDefinedChecks` below is the one control that deliberately ties
    # them together -- it hands the mesher's limits back to checkMesh as
    # user-defined criteria, which is a thing a user may want and never a
    # thing that should happen behind their back.
    #
    # Every default here is OpenFOAM 13's own (`checkMesh -help`:
    # non-orthogonality 70, skewness 4) or off, so the command line a case
    # generates is byte-identical to the one it generated before this block
    # existed.
    'meshCheck': {
        # MEASURED on OpenFOAM 13, build 13-58ed5c2046ef, on a sheared block:
        # at the default 70 the mesh is "Mesh OK."; at 35 the same mesh
        # reports 1140 severely non-orthogonal faces and "Failed 1 mesh
        # checks." The threshold decides the verdict, and until now no user
        # could reach it.
        'nonOrthThreshold': FloatType().setRange(0, 180).setDefault(70),
        'skewThreshold': FloatType().setLowLimit(0).setDefault(4),
        # `-meshQuality`: read user-defined criteria from
        # system/meshQualityDict. MEASURED: enables "user-defined geometry
        # checks" and writes the offending faces to a `meshQualityFaces`
        # faceSet. Off by default; when on, the case writer emits
        # system/meshQualityDict from the same meshQuality record that fills
        # snappyHexMeshDict's meshQualityControls.
        'userDefinedChecks': BoolType(False),
        # `-noTopology`: skip the topology checks. For a mesh whose topology
        # is known-good and whose check is slow. MEASURED to skip the whole
        # "Checking topology" section.
        'skipTopology': BoolType(False),
        # `-writeSurfaces`: reconstruct and write the faceSets and cellSets of
        # the problem faces as a surface, under
        # postProcessing/checkMesh/<instance>/. MEASURED as strictly separate
        # from `-writeSets`, which writes the sets themselves into
        # constant/polyMesh/sets: with only `-writeSets` the sets appear and
        # postProcessing stays empty; with only `-writeSurfaces` the reverse.
        # There is no `surfaceFormat` key. v13's checkMesh reads that one
        # option into both its surface writer and its set writer
        # (checkMesh.C:164-168), and this product always passes -writeSets,
        # so any value but the default aborts the check. Measured: exit 1,
        # "Unknown write type obj".
        'writeSurfaces': BoolType(False),
        # Plan 37 UF18. The three switches every run has always carried,
        # now the user's to turn off. Defaults on, so a project that never
        # touches them runs `-allTopology -allGeometry -writeSets` exactly
        # as before. MEASURED on v13 (plans/evidence/plan37/
        # uf18-v13-checkmesh-sets.md): -writeSets writes every failing set
        # into <instance>/polyMesh/sets and the point sets (unusedPoints,
        # shortEdges, ...) as points under postProcessing/checkMesh; it
        # never writes a face surface -- that is -writeSurfaces alone.
        'allTopology': BoolType(True),
        'allGeometry': BoolType(True),
        'writeSets': BoolType(True),
    },
    # Plan 31 (surface_features.rest). Everything v13's ``surfaceFeatures``
    # reads beyond ``surfaces`` and ``includedAngle``, which were the only two
    # keys this product could write. VERIFIED against
    # ``applications/utilities/surface/surfaceFeatures/surfaceFeatures.C`` on
    # build ``13-58ed5c2046ef``, line numbers in the comments below.
    #
    # Every default here is the utility's own, and the writer emits a key only
    # where it differs, so an existing case gets the same surfaceFeaturesDict
    # it got before this block existed.
    #
    # Deliberately absent, with reasons:
    #   curvature       -- MEASURED to segfault (exit 139) on this build, on a
    #                      clean closed-manifold sphere, reproduced three
    #                      times. A control that crashes the utility is worse
    #                      than no control.
    #   files, baffles  -- name external surfaces this product does not stage.
    #
    # Plan 37 UF19 added ``subsetFeatures{insideBox,outsideBox,plane}`` and
    # ``addFeatures`` (last block below), with the validation that makes a
    # typed-in box safe: v13 extracts zero edges from an inverted box and
    # exits 0, so the writer refuses one instead. (v13's addFeatures reads
    # only ``name``; the ``flip`` key some documentation shows is ESI's.)
    'surfaceFeatures': {
        # L112. Extract from the geometry alone, ignoring the surface's own
        # region boundaries, so a tessellation split into patches does not
        # gain a feature edge at every patch seam.
        'geometricTestOnly': BoolType(False),
        # L222-224. Both are "off" at zero: the utility trims only when
        # ``minElem > 0 || minLen > 0``. This is the filter for the spurious
        # short edges a poor tessellation produces.
        'trimMinLength': FloatType().setLowLimit(0).setDefault(0),
        'trimMinElements': IntType().setLowLimit(0).setDefault(0),
        # L282, L294. The utility keeps both by default ("yes"); turning one
        # off *removes* those edges from the feature set. Named for what they
        # do rather than for the dictionary key, which reads backwards.
        'keepNonManifoldEdges': BoolType(True),
        'keepOpenEdges': BoolType(True),
        # L447-465. ``pointCloseness`` is not here: it is not a preference,
        # it is a requirement of span-based refinement and the case writer
        # turns it on for exactly the surfaces that need it.
        'faceCloseness': BoolType(False),
        'internalAngleTolerance': FloatType().setRange(0, 180).setDefault(80),
        'externalAngleTolerance': FloatType().setRange(0, 180).setDefault(80),
        # L174 and L617. ``maxFeatureProximity`` is MUST_READ once
        # ``featureProximity`` is on -- the utility aborts without it -- so
        # the writer emits the pair together or neither.
        'featureProximity': BoolType(False),
        'maxFeatureProximity': FloatType().setLowLimit(0).setDefault(1),
        # L165-169. Diagnostics. ``verboseObj`` is only meaningful with
        # ``writeObj``; the writer says so rather than silently dropping it.
        'writeObj': BoolType(False),
        'verboseObj': BoolType(False),
        # Stored as `writeVtk` so the facade's snake-case id reads
        # `write_vtk` rather than `write_v_t_k`; the dictionary key the
        # writer emits is v13's own `writeVTK`.
        'writeVtk': BoolType(False),
        # Plan 37 UF19. subsetFeatures box and plane (surfaceFeatures.C:
        # 245-321). The box keeps an edge whose MIDPOINT it contains
        # (surfaceFeatures.C:1503, selectBox); the plane keeps an edge whose
        # segment CROSSES it (:1523, selectCutEdges). Coordinates are in the
        # staged surface file's own frame: the utility reads the triSurface
        # raw, without snappyHexMeshDict's geometry ``scale``. Nothing is
        # written while ``subsetBox`` is none and ``subsetPlane`` is off, so
        # the coordinates below are inert until switched on.
        'subsetBox': EnumType(FeatureSubsetBox).setDefault(
            FeatureSubsetBox.NONE),
        'subsetBoxMin': VectorComposite().setDefault(0, 0, 0).schema(),
        'subsetBoxMax': VectorComposite().setDefault(1, 1, 1).schema(),
        'subsetPlane': BoolType(False),
        'subsetPlanePoint': VectorComposite().setDefault(0, 0, 0).schema(),
        'subsetPlaneNormal': VectorComposite().setDefault(1, 0, 0).schema(),
        # Plan 37 UF19. addFeatures (surfaceFeatures.C:363-385): an OpenFOAM
        # ``extendedFeatureEdgeMesh`` file added -- after the subset, so it
        # is never filtered -- to the first surface's feature set. The writer
        # copies it into the case under a content-hashed name, so a changed
        # file is a changed dictionary and a stale extraction.
        'addFeaturesFile': TextType().setOptional(),
    },
    'snappyAdvanced': {
        # C31-11. ``snappyHexMesh.C:715`` reads ``keepPatches`` off the top
        # level of the dictionary with ``lookupOrDefault(..., false)``, and
        # three call sites (``:1168``, ``:1214``, ``:1271``) use it to decide
        # whether to delete patches that ended the run with no faces. With it
        # on, a patch that was named but never intersected still exists in
        # ``constant/polyMesh/boundary`` -- which is what a downstream case
        # setup expecting a fixed patch list needs. DEFAULT leaves the key
        # out, so a case written before this control is unchanged.
        'keepPatches': EnumType(OptionalToggle).setDefault(
            OptionalToggle.DEFAULT),
        # snappyHexMesh's own diagnostic output.  Every flag is off by default
        # and nothing is written unless one is on, so a case that never opens
        # this page produces the dictionary it always did.
        'writeFlags': {
            'scalarLevels': BoolType(False),
            'layerSets': BoolType(False),
            'layerFields': BoolType(False),
        },
        'debugFlags': {
            'mesh': BoolType(False),
            'intersections': BoolType(False),
            'featureSeeds': BoolType(False),
            'attraction': BoolType(False),
            'layerInfo': BoolType(False),
        },
    }
}


#: Every place this document quotes the key of one of its own lists.
#:
#: A list key is an identity, and a referring field is an ordinary
#: ``IntType()``: nothing in the schema distinguishes ``volume``, which names
#: another geometry row, from ``nSurfaceLayers``, which is a count. So the
#: quotations have to be declared, and this is the declaration. It is read by
#: the merge, which renumbers an element when two working copies both added
#: one at the same key (DP-16) and has to carry every reference with it.
#:
#: ``castellationGroup`` appears twice on purpose. One field keys into two
#: different lists -- a surface row's group is a ``refinementSurfaces`` key
#: and a volume row's is a ``refinementVolumes`` key -- and only ``gType``
#: says which, exactly as ``castellation_page`` reads it.
#:
#: A list left out here is one whose keys nothing quotes. That is true of
#: ``region``, ``interfacePairs`` and the ``gmsh`` collections, which reach
#: geometry through prepared scope *names* rather than row ids, and of the
#: ``baseGrid`` collections, whose ``vertices``/``start``/``end`` are
#: positions in the numerically sorted list rather than keys of it -- and a
#: renumber only ever appends, so those positions do not move.
ID_REFERENCES = (
    # A surface row names the volume row that owns it.
    IdReference('geometry', 'geometry/*/volume'),
    # A geometry row names its castellation refinement group.
    IdReference('castellation/refinementSurfaces', 'geometry/*/castellationGroup',
                condition=('gType', GeometryType.SURFACE.value)),
    IdReference('castellation/refinementVolumes', 'geometry/*/castellationGroup',
                condition=('gType', GeometryType.VOLUME.value)),
    # A geometry row names its layer group, once per side of a baffle.
    IdReference('addLayers/layers', 'geometry/*/layerGroup'),
    IdReference('addLayers/layers', 'geometry/*/slaveLayerGroup'),
    # Plan 49 SR1. A relation names the surface row on each of its sides.
    IdReference('geometry', 'surfaceRelations/*/ownerSurface'),
    IdReference('geometry', 'surfaceRelations/*/neighbourSurface'),
)


#: Lists whose elements are named by *position* rather than by key, and which
#: therefore must never be renumbered behind an author's back.
#:
#: ``baseGrid/vertices`` is the one. A block's ``vertices`` is eight indices
#: into the vertex collection read in numeric key order, an edge's
#: ``start``/``end`` are two more, and a patch's ``faces`` are chunks of four
#: -- see ``background_mesh.from_records``, which builds the coordinate list
#: and then indexes into it. Nothing quotes a vertex *key*, so ``ID_REFERENCES``
#: has nothing to carry; what moves is every index at once.
#:
#: The DP-16 renumber puts an incoming addition above every key either side
#: holds. On a keyed list that is invisible to the referrers, which is the
#: whole point. On this one it is not: the other copy's vertices now occupy
#: the positions the incoming copy counted from, so the incoming blocks,
#: edges and patches silently name somebody else's corners. Two authors each
#: extending one background topology are not adding independent elements --
#: they are editing one indexed sequence -- so the merge reports the collision
#: instead of renumbering it away.
#:
#: A copy that adds only blocks, edges or patches is not affected: those are
#: renumbered as usual, because appending vertices never moves an existing
#: vertex's position, and only a collision *within the vertex list* shifts it.
POSITION_ADDRESSED_LISTS = (
    'baseGrid/vertices',
)


def _resetOutOfRange(values: dict, node: dict) -> None:
    """Put each scalar of *values* its *node* schema refuses back to default.

    DP-597. Only range and type refusals are reset; the value a user set is
    kept whenever the schema still accepts it.
    """
    for key, primitive in node.items():
        if key not in values:
            continue
        if isinstance(primitive, dict):
            if isinstance(values[key], dict):
                _resetOutOfRange(values[key], primitive)
            continue
        if not isinstance(primitive, FloatType):
            continue
        try:
            primitive.validate(values[key], key)
        except ValidationError:
            values[key] = (primitive.default() if primitive.isRequired()
                           else None)


#: Plan 40 U1 (DEF, 2026-10-11). The addLayers defaults before the U1
#: change. ``migrateDocument`` writes them into a saved document that holds
#: no value, because that document was meshed with them.
LAYER_DEFAULTS_BEFORE_U1 = {
    'featureAngle': 60,
    'maxThicknessToMedialRatio': 0.3,
    'minMedialAxisAngle': 90,
    'nSmoothSurfaceNormals': 1,
    'nRelaxIter': 10,
    'detectExtrusionIsland': OptionalToggle.DEFAULT.value,
}


def _migrateFeatureSnapping(snap: dict, notes=None) -> None:
    """DP-5712. Read a saved feature-snap setting as the one choice."""
    if 'featureSnapType' in snap:
        stored = snap.pop('featureSnapType')
        stored = getattr(stored, 'value', stored)
        snap.setdefault(
            'featureSnapping',
            FeatureSnapping.IMPLICIT.value
            if str(stored) == FeatureSnapType.IMPLICIT.value
            else FeatureSnapping.EXPLICIT.value)
    if 'implicitFeatureSnap' not in snap and 'explicitFeatureSnap' not in snap:
        return

    def switch(key, default):
        value = snap.pop(key, default)
        if isinstance(value, str):
            return value.strip().lower() in ('true', 'yes', 'on', '1')
        return bool(value)

    implicit = switch('implicitFeatureSnap', False)
    explicit = switch('explicitFeatureSnap', True)
    if explicit:
        choice = FeatureSnapping.EXPLICIT.value
    elif implicit:
        choice = FeatureSnapping.IMPLICIT.value
    else:
        choice = FeatureSnapping.NONE.value
    snap.setdefault('featureSnapping', choice)
    if explicit and implicit and notes is not None:
        notes.append(
            'Snap: this project was saved with both explicit and implicit '
            'feature snapping on. Feature snapping is one choice now, and '
            'the project opens with Explicit.')


def migrateDocument(document, notes=None):
    """Rewrite a saved document onto the current field names, in place.

    ``notes``, when given, is a list the migration appends one sentence to
    for every saved value it had to read differently, so the window can say
    so in the Console when the project opens.

    There is no version ladder here on purpose (see ``mesh/targetSolver``):
    the loader refuses any version it does not recognise, so bumping
    ``CURRENT_CONFIGURATIONS_VERSION`` for a field change would make every
    existing project unopenable. Absent leaves are filled from the schema by
    ``validateData(fillWithDefault=True)``, and keys the schema no longer
    names are dropped by it -- which is why a *renamed* field has to be read
    here, before validation throws the old spelling away.

    Three renames are handled:

    * ``snap/featureSnapType`` (an enum) and the two switches that replaced
      it, ``implicitFeatureSnap`` and ``explicitFeatureSnap``, become the one
      ``featureSnapping`` choice (DP-5712). A project saved with both
      switches on opens as explicit, and a note says so.
    * a layer group with no ``layerPolicy`` gets one from its count: one or
      more layers is ``grow``, zero is ``freeze``.
    * ``addLayers/minMedianAxisAngle`` becomes ``minMedialAxisAngle`` (Plan 30
      F-18). OpenFOAM 13 spells it *medial*; the misspelling survives in the
      release only as the second name of a ``lookupBackwardsCompatible`` pair,
      and it survived here because nothing ever compared the two. The value a
      user set is carried across, so no project loses a tuned angle.

    One meaning is handled: a Gmsh layer block saved before the surfaces
    were a choice. ``foammesh.core.gmsh.layer_migration`` reads it, because
    the reading has to be the same one the derivation and the page apply.

    One move is handled: a volume's ``bands`` ramp becomes rows of
    ``castellation/volumeBands`` (DP-2210), see ``foammesh.db.volume_bands``.

    One conversion is handled: Plan 49 SR1's surface intent. Each saved
    surface's ``cfdType``, switches, zone and name-implied purpose, and each
    ``interfacePairs`` row, become ``surfaceRole``, ``boundaryCategory``,
    ``meshPatchType`` and ``surfaceRelations`` where that is unambiguous, and
    an unresolved repair item where it is not; the legacy values are kept as
    saved. See ``foammesh.db.surface_intent.migrate_surface_intent``.

    One removal is handled: ``mesh/intent`` (Plan 30 WP-09, F-23). Validation
    would drop it anyway; it is dropped here so that a case saved with the six
    sizing fields never reaches a reader that still expects them, and so that
    the removal has a name and a test rather than being a silent side effect
    of an unrelated pass.
    """
    if not isinstance(document, dict):
        return document
    from foammesh.core.gmsh.layer_migration import migrate_document

    migrate_document(document)
    mesh = document.get('mesh')
    if isinstance(mesh, dict):
        mesh.pop('intent', None)
        # DP-594. The order and cells were free text, and a value no
        # decomposition can use would now refuse to load; it was already
        # refused at generation, so it opens as the default instead.
        execution = mesh.get('execution')
        if isinstance(execution, dict):
            order = execution.get('decompositionOrder')
            if order is not None and str(getattr(order, 'value', order))                     not in {item.value for item in DecompositionOrder}:
                execution['decompositionOrder'] = DecompositionOrder.XYZ.value
            if not DecompositionCellsType.usable(
                    execution.get('decompositionCells')):
                execution['decompositionCells'] = ''
    # DP-597. A threshold saved outside the range it now has would refuse to
    # load; it opens as the default (unset, for a relaxed one) instead.
    quality = document.get('meshQuality')
    if isinstance(quality, dict):
        _resetOutOfRange(quality, schema['meshQuality'])
    snap = document.get('snap')
    if isinstance(snap, dict):
        _migrateFeatureSnapping(snap, notes)
    # DP-2210 (Plan 43 LY13 D1). A volume's distance ramp used to be saved
    # inside the volume (``refinementVolumes/<id>/bands``); the guided editor
    # and the case builder use ``castellation/volumeBands``, so a saved ramp
    # moves there and a live edit is never beaten by a hidden second copy.
    castellationSection = document.get('castellation')
    if isinstance(castellationSection, dict):
        from foammesh.db.volume_bands import migrate_legacy_bands
        migrate_legacy_bands(castellationSection)
    if 'version' in document:
        # Plan 40 UXA2. A saved case has had its say about refinement groups.
        castellation = document.get('castellation')
        if isinstance(castellation, dict):
            castellation.setdefault('defaulted', True)
        elif castellation is None:
            document['castellation'] = {'defaulted': True}
        # Plan 40 UXA1. A saved case ran on diagonal / 40 = Coarse.
        meshSection = document.get('mesh')
        if not isinstance(meshSection, dict):
            meshSection = document['mesh'] = {}
        meshSection.setdefault('sizePreset', MeshSizePreset.COARSE.value)
        # Plan 40 UXA1. A saved case ran with layers off and a 0.6 mm first
        # layer; it reopens that way.
        gmshSection = document.get('gmsh')
        if isinstance(gmshSection, dict):
            layerBlock = gmshSection.get('boundaryLayers')
            if not isinstance(layerBlock, dict):
                layerBlock = gmshSection['boundaryLayers'] = {}
            layerBlock.setdefault('enabled', False)
            layerBlock.setdefault('patchMode',
                                  GmshLayerPatchMode.SELECTED.value)
            layerBlock.setdefault('firstHeight', 0.0006)
    _migrateCurvature(document)
    _migrateRetries(document)
    baseGrid = document.get('baseGrid')
    if isinstance(baseGrid, dict):
        # Plan 40 UXA3. Before this the default mode was `counts`, so a
        # document that holds no mode was running on counts.
        baseGrid.setdefault('sizingMode', BaseGridSizingMode.COUNTS.value)
        _migrateGrading(baseGrid)
    elif baseGrid is None and 'version' in document:
        document['baseGrid'] = {
            'sizingMode': BaseGridSizingMode.COUNTS.value}
    addLayers = document.get('addLayers')
    if isinstance(addLayers, dict):
        # Plan 40 U1 (DEF). The layer defaults changed; a saved case that
        # stored none of these ran on the old ones and keeps them.
        for key, old in LAYER_DEFAULTS_BEFORE_U1.items():
            if key not in addLayers and not (
                    key == 'minMedialAxisAngle'
                    and 'minMedianAxisAngle' in addLayers):
                addLayers[key] = old
    if isinstance(addLayers, dict) and 'minMedianAxisAngle' in addLayers:
        retired = addLayers.pop('minMedianAxisAngle')
        addLayers.setdefault('minMedialAxisAngle', retired)
    layers = addLayers.get('layers') if isinstance(addLayers, dict) else None
    if isinstance(addLayers, dict) and 'defaulted' not in addLayers             and isinstance(layers, dict) and layers:
        # Plan 37 UF2 (DP-1028). A case saved before the flag existed that
        # already holds a layer group has had its say, whether the page made
        # the group or the user did: it counts as defaulted, so deleting its
        # last group does not summon a new one. A case with none is still
        # offered the default, once.
        addLayers['defaulted'] = True
    if isinstance(layers, dict):
        # DP-599. A stack value saved at or below zero would refuse to load;
        # it opens as the default instead.
        for group in layers.values():
            if isinstance(group, dict):
                _resetOutOfRange(group, layer)
        for group in layers.values():
            if not isinstance(group, dict) or 'layerPolicy' in group:
                continue
            try:
                count = int(str(group.get('nSurfaceLayers', 1)).strip() or 1)
            except ValueError:
                count = 1
            group['layerPolicy'] = (
                LayerPolicy.GROW.value if count >= 1
                else LayerPolicy.FREEZE.value)
    # Plan 49 SR1. Last, so it reads the document every rename above has
    # already settled.
    from foammesh.db.surface_intent import migrate_surface_intent
    migrate_surface_intent(document, notes)
    return document


def _migrateRetries(document):
    """Plan 48 DP-2952: ``gmsh/algorithms/maxRetries`` is its own number.

    Before it, the fallback box set ``Mesh.MaxRetries`` too: 10 ticked, 0
    unticked. A project saved then holds no number, and the schema default
    (Gmsh's 10) would retry a project whose box was unticked; it gets the 0
    its box gave it. Read as ``BoolType`` reads the box, so the two agree.
    """
    gmsh = document.get('gmsh')
    algorithms = gmsh.get('algorithms') if isinstance(gmsh, dict) else None
    if not isinstance(algorithms, dict) or 'maxRetries' in algorithms:
        return
    if 'algorithmFallback' in algorithms and not algorithms['algorithmFallback']:
        algorithms['maxRetries'] = 0


def _migrateCurvature(document):
    """Plan 48 DP-3035: ``gmsh/globalSizing/minimumElementsPerTwoPi`` is gone.

    It was the older Gmsh name for ``fromCurvature`` (Mesh.MeshSizeFromCurvature)
    and the run wrote it over the curvature whenever it asked for something
    (above 0), so a stored value above 0 becomes the curvature, kept inside the
    range that control has. A stored 0 never asked for anything and is dropped.
    """
    sizing = (document.get('gmsh') or {}).get('globalSizing')         if isinstance(document.get('gmsh'), dict) else None
    if not isinstance(sizing, dict) or 'minimumElementsPerTwoPi' not in sizing:
        return
    stored = sizing.pop('minimumElementsPerTwoPi')
    stored = getattr(stored, 'value', stored)
    try:
        count = int(float(str(stored).strip() or 0))
    except ValueError:
        count = 0
    if count > 0:
        sizing['fromCurvature'] = min(count, 50)


def _migrateGrading(baseGrid):
    """Plan 37 UF12 (DP-1033): a grading saved as a signed ratio, read as a side.

    Every project writes the ``blockMeshDict`` it wrote before; only what the
    page shows changes, and ``gradingNotice`` says so once.

    * The default block: a ratio of one or above is Start at that ratio (the
      direction it always wrote); a ratio below one is End at its reciprocal.
    * An authored block: the ratio it *wrote* -- the reciprocal, where the
      retired "toward start" switch was on -- is Start above one, End at the
      reciprocal below one, and Start at one (uniform). The text beside it is
      rewritten to the token the preset renders, which is the token that was
      written. A segmented profile stays a Custom profile with its text
      untouched: the switch never reached one, and is dropped. Text that does
      not parse stays a Custom profile, for the validator to refuse as before.
    """
    from foammesh.openfoam import background_mesh as bm

    notes = []
    grading = baseGrid.get('grading')
    if 'gradingFine' not in baseGrid and isinstance(grading, dict):
        fine = {}
        for axis in 'xyz':
            raw = grading.get(axis)
            try:
                value = float(str(raw).strip())
            except (TypeError, ValueError):
                continue
            if 0 < value < 1:
                # Fifteen figures, so the twelve-figure reciprocal the
                # writer renders from it is the number that was stored.
                grading[axis] = f'{1.0 / value:.15g}'
                fine[axis] = GradingFine.END.value
                notes.append(
                    f'Grading {axis.upper()} of the background block was '
                    f'stored as {str(raw).strip()}, a ratio below one: it now '
                    f'reads ratio {grading[axis]} with Fine cells at End. '
                    'The small cells are where they were.')
        if fine:
            baseGrid['gradingFine'] = {
                axis: fine.get(axis, GradingFine.START.value) for axis in 'xyz'}
    blocks = baseGrid.get('blocks')
    if isinstance(blocks, dict):
        for key, block in blocks.items():
            if not isinstance(block, dict):
                continue
            label = str(block.get('name') or '').strip() or f'Block {key}'
            for axis in 'XYZ':
                flag = block.pop(f'grading{axis}TowardStart', None)
                if f'grading{axis}Fine' in block:
                    continue
                flagged = str(getattr(flag, 'value', flag)).strip().lower() \
                    in {'true', '1', 'yes'}
                custom = BlockGradingFine.CUSTOM_PROFILE.value
                try:
                    spec = bm.parse_grading(block.get(f'grading{axis}'))
                except bm.BackgroundMeshError:
                    block[f'grading{axis}Fine'] = custom
                    continue
                if spec.segments:
                    block[f'grading{axis}Fine'] = custom
                    if flagged:
                        notes.append(
                            f'{label}, {axis}: the "toward start" switch was '
                            'on a segmented profile, which it never changed. '
                            'The profile is kept as typed.')
                    continue
                written = spec.ratio
                if written <= 0:
                    block[f'grading{axis}Fine'] = custom
                    continue
                if flagged:
                    written = 1.0 / written
                if written < 1:
                    side, ratio = BlockGradingFine.END.value, 1.0 / written
                else:
                    side, ratio = BlockGradingFine.START.value, written
                block[f'grading{axis}Fine'] = side
                block[f'grading{axis}Ratio'] = f'{ratio:.12g}'
                block[f'grading{axis}'] = bm.preset_grading(
                    side, ratio).render()
                if flagged and ratio != 1:
                    notes.append(
                        f'{label}, {axis}: "toward start" was on, which put '
                        'the small cells at the end. They are still at the '
                        'end, and Fine cells at now says End; choose Start '
                        'to move them.')
    if notes and not str(baseGrid.get('gradingNotice') or '').strip():
        baseGrid['gradingNotice'] = ' '.join(notes)
