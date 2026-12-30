"""Every file Gmsh 4.15.2 writes, and what each can carry (Plan 41 GN15).

The Export page of the Gmsh route offers this list.  Nothing here asks which
solver the mesh is for: a writer either carries the mesh in hand or it does
not, and when it does not the page says why, in the words of
:func:`refusal`, before the file is written.  Nothing upstream (the Method
page, the algorithm, the element order) is changed to fit a writer.

Every limit below was measured on the installed Gmsh 4.15.2 on 2026-10-09
(``plans/evidence/plan41/gn15/writer-probe.json``): a tetrahedral and a
hexahedral box meshed at order 1, 2 and 3, written in every extension Gmsh
accepts, and read back -- by Gmsh where Gmsh has a reader, otherwise by the
plain readers of :mod:`export_verify`.  The orders a format carries are the
orders whose node and element counts survive that read-back; a format whose
file kept the nodes but wrote the elements with a card that cannot hold them
(Abaqus at order 3 gets a 3-node shell card with ten nodes) is held to the
order whose cards are valid.

Plan 48 GM4 (output honesty).  The orders above are the measured limits of
each writer for a mesh of one kind.  What a writer does with a mesh of any
kind -- 2D or 3D, one element family or several, any order, partitioned or
not, periodic or not -- is the measured target matrix
(``plans/evidence/plan48/target-matrix.json``, written by
``plans/evidence/plan48/fragments/gm4/matrix``): every cell is SUPPORTED,
CONVERTED (only through a conversion the user chooses, validated on its own)
or REFUSED with its reason.  :func:`refusal` reads the matrix; the limits in
the :class:`Writer` table answer for a mesh the matrix has no cell for.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from foammesh.core.quantities import names_text

from . import option_catalogue as catalogue

TET, HEX, PRISM, PYRAMID = 'tetrahedron', 'hexahedron', 'prism', 'pyramid'
TRI, QUAD, LINE, POINT = 'triangle', 'quadrangle', 'line', 'point'
VOLUME_FAMILIES = (TET, HEX, PRISM, PYRAMID)
SURFACE_FAMILIES = (TRI, QUAD)

MESH, SURFACE, GEOMETRY, FOAM, FLUENT = (
    'mesh', 'surface', 'geometry', 'openfoam', 'fluent')


#: DP-1437 (user, 2026-10-23): the Medit (.mesh) export is retired. Gmsh
#: 4.15.2's Medit writer (``GModel::writeMESH``) reads the order of the first
#: face's ``triangles[0]`` and the first region's ``tetrahedra[0]`` without
#: looking whether they exist, so a boundary-layer (tet+prism) mesh segfaults
#: the session and some triangle/quadrangle surface meshes crash it too
#: (measured on the kept pipe mesh: exit 139, a file cut off after the
#: vertices).  FoamMesh no longer offers the writer anywhere; a project, job,
#: API call or options file that names it is refused with this sentence.
#: Reading .mesh files (Open / Merge) stays: only the writer crashes.
MEDIT_RETIRED = catalogue.MEDIT_RETIRED
#: Writer ids that were offered once and are refused now, with the sentence.
RETIRED_WRITERS = {'mesh': MEDIT_RETIRED, 'medit': MEDIT_RETIRED,
                   'meshb': MEDIT_RETIRED}
#: File suffixes only a retired writer writes.
RETIRED_SUFFIXES = {'.mesh': MEDIT_RETIRED, '.meshb': MEDIT_RETIRED}


class RetiredWriter(KeyError):
    """A writer id FoamMesh offered once and has retired; ``str()`` is the
    sentence the user reads."""

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else ''


def retired(writer_id) -> str:
    """The retirement sentence for *writer_id*, or ``''``."""
    return RETIRED_WRITERS.get(str(writer_id or '').strip().lower(), '')


def retired_path(path) -> str:
    """The retirement sentence when *path* names a retired format, or ``''``."""
    text = str(path or '').lower()
    for suffix, sentence in RETIRED_SUFFIXES.items():
        if text.endswith(suffix):
            return sentence
    return ''


def diffpack_refusal(facts) -> str:
    """SG15A. Why Gmsh's Diffpack writer cannot carry this mesh, or ``''``.

    Measured on the kept pipe mesh read back by Gmsh 4.15.2: of 24,288 prisms
    and 42,256 tetrahedra the file holds the tetrahedra only (9,217 of 21,367
    nodes). Tetrahedral and hexahedral meshes write and read back whole.
    """
    gone = [name for name in facts.volume_families()
            if name in (PRISM, PYRAMID)]
    if gone:
        return ("Gmsh 4.15.2's Diffpack writer drops "
                f"{' and '.join(gone)} elements (the file would hold the "
                'rest of the mesh only); write MSH, VTK, MED or another '
                'format instead')
    return ''


#: What a geometry writer says when the session holds a mesh and no model.
NO_CAD = ('the open session holds a mesh read from a file and no CAD model, '
          'and this format writes the CAD model; import or build geometry '
          'first, or write a mesh format')


@dataclass(frozen=True)
class Writer:
    id: str
    label: str
    suffix: str
    kind: str = MESH
    #: highest order carried, for tetrahedra and for the other volume
    #: families (hexahedra were measured; prisms and pyramids follow them).
    tet_order: int = 3
    other_order: int = 3
    #: ``gmsh`` read back by Gmsh, ``text`` by export_verify, ``file`` only
    #: that the file exists and is not empty.
    verify: str = 'gmsh'
    #: Gmsh options (F-16) this writer reads.
    options: tuple = ()
    #: Extra files the writer creates beside the one named (suffix appended
    #: to the full name), when the named file itself is not created.
    companions: tuple = ()
    only_volume_families: tuple | None = None
    #: a surface writer that stores triangles only (quadrangles are written
    #: as nothing).
    triangles_only: bool = False
    unavailable: str = ''
    notes: str = ''

    def limit(self, family: str) -> int:
        return self.tet_order if family in (TET, TRI, LINE, POINT) \
            else self.other_order


_COMMON = ('Mesh.SaveAll', 'Mesh.ScalingFactor')
_MSH = _COMMON + (
    'Mesh.MshFileVersion', 'Mesh.Binary', 'Mesh.SaveParametric',
    'Mesh.SaveTopology', 'Mesh.SaveWithoutOrphans', 'Mesh.SaveElementTagType',
    'Mesh.PartitionSplitMeshFiles', 'Mesh.PartitionTopologyFile',
    'Mesh.PartitionCreateTopology', 'Mesh.PartitionCreatePhysicals',
    'Mesh.PartitionCreateGhostCells', 'Mesh.PartitionOldStyleMsh2',
    'Mesh.SaveGroupsOfNodes', 'Mesh.SaveGroupsOfElements')
_GROUPS = _COMMON + ('Mesh.SaveGroupsOfNodes', 'Mesh.SaveGroupsOfElements')

#: DP-7492. What is said of a file that keeps the few digits Gmsh writes:
#: the short Nastran fields asked for in the Gmsh options, or a file whose
#: rows could not be matched to the mesh.
_SHORT = ('the coordinates in this file are rounded to about {} digits, so '
          'thin cells far from the origin can change shape')
_NASTRAN_SHORT = (_SHORT.format('6') + '; set Mesh.BdfFieldFormat to 2 in '
                  'the Gmsh options for the long fields')
#: MEASURED (4.15.2): the mesh writers that ignore the physical groups.
WRITES_EVERY_CELL = ('mail', 'celum')

SHORT_COORDINATES = {'bdf': _NASTRAN_SHORT, 'nas': _NASTRAN_SHORT,
                     'rad': _SHORT.format('6'), 'off': _SHORT.format('6'),
                     'celum': _SHORT.format('6'), 'x3d': _SHORT.format('6')}

WRITERS: tuple[Writer, ...] = (
    Writer('msh', 'Gmsh mesh (.msh)', '.msh', options=_MSH,
           notes='Versions 1, 2.2, 3.0, 4.0 and 4.1, ASCII or binary where '
                 'Gmsh writes it; any order.'),
    Writer('unv', 'I-DEAS Universal (.unv)', '.unv', tet_order=2,
           other_order=1, options=_GROUPS + ('Mesh.UnvStrictFormat',)),
    Writer('vtk', 'VTK legacy (.vtk)', '.vtk', options=_COMMON + ('Mesh.Binary',)),
    Writer('med', 'MED (.med), SALOME and Code_Aster', '.med', tet_order=2,
           other_order=2,
           options=_GROUPS + ('Mesh.MedFileMinorVersion',
                              'Mesh.MedImportGroupsOfNodes')),
    Writer('cgns', 'CGNS (.cgns)', '.cgns',
           options=_COMMON + ('Mesh.CgnsExportStructured',
                              'Mesh.CgnsImportOrder',
                              'Mesh.CgnsImportIgnoreBC',
                              'Mesh.CgnsImportIgnoreSolution')),
    Writer('su2', 'SU2 (.su2)', '.su2', tet_order=2, other_order=2,
           verify='text', options=_COMMON,
           notes='Order 3 would be written as a Lagrange card (VTK type 71) '
                 'that SU2 has no element for.'),
    Writer('bdf', 'Nastran bulk data (.bdf)', '.bdf', tet_order=2,
           other_order=1, options=_COMMON),
    Writer('nas', 'Nastran (.nas)', '.nas', tet_order=2, other_order=1,
           options=_COMMON),
    Writer('inp', 'Abaqus (.inp)', '.inp', tet_order=2, other_order=2,
           verify='text', options=_GROUPS),
    Writer('key', 'LS-DYNA keyword (.key)', '.key', tet_order=2,
           other_order=2, verify='text', options=_COMMON),
    Writer('rad', 'Radioss (.rad)', '.rad', tet_order=2, other_order=2,
           verify='text', options=_COMMON),
    Writer('neu', 'Gambit neutral (.neu)', '.neu', tet_order=2,
           other_order=2, verify='text', options=_COMMON),
    Writer('dat', 'Tochnog (.dat)', '.dat', tet_order=2, other_order=2,
           verify='text', options=_COMMON),
    Writer('diff', 'Diffpack (.diff)', '.diff', tet_order=2, other_order=2,
           options=_COMMON),
    Writer('ir3', 'IR3 (.ir3)', '.ir3', tet_order=2, other_order=2,
           verify='text', options=_COMMON),
    Writer('p3d', 'Plot3D (.p3d)', '.p3d', tet_order=1, other_order=1,
           verify='file', options=_COMMON, only_volume_families=(HEX,),
           notes='Structured blocks: Gmsh writes an empty file for any mesh '
                 'that is not hexahedral (measured).'),
    Writer('m', 'Matlab (.m)', '.m', verify='text', options=_COMMON),
    Writer('mail', 'MAIL (.mail)', '.mail', tet_order=1, other_order=1,
           verify='text', options=_COMMON,
           notes='Written above order 1 with every node, but the element '
                 'cards could not be read back, so order 1 only.'),
    Writer('celum', 'Celum (.celum_f and .celum_s)', '.celum', verify='file',
           companions=('_f', '_s'), options=_COMMON, triangles_only=True,
           notes='Gmsh writes two files, name.celum_f and name.celum_s, and '
                 'none called name.celum (measured).'),
    Writer('stl', 'STL surface (.stl)', '.stl', kind=SURFACE, verify='gmsh',
           options=('Mesh.Binary', 'Mesh.StlOneSolidPerSurface',
                    'Mesh.StlLinearDeflection', 'Mesh.StlAngularDeflection',
                    'Mesh.SaveAll', 'Mesh.ScalingFactor')),
    Writer('obj', 'Wavefront OBJ surface (.obj)', '.obj', kind=SURFACE,
           tet_order=1, other_order=1, options=_COMMON,
           notes='Order 2 and 3 triangles read back as no elements (measured).'),
    Writer('off', 'OFF surface (.off)', '.off', kind=SURFACE, options=_COMMON),
    Writer('ply2', 'PLY2 surface (.ply2)', '.ply2', kind=SURFACE,
           triangles_only=True,
           options=_COMMON + ('Mesh.Binary',)),
    Writer('wrl', 'VRML surface (.wrl)', '.wrl', kind=SURFACE, tet_order=1,
           other_order=1, options=_COMMON,
           notes='Order 2 and 3 triangles are subdivided on writing (measured).'),
    Writer('x3d', 'X3D surface (.x3d)', '.x3d', kind=SURFACE, verify='file',
           other_order=1, options=_COMMON,
           notes='Order 2 and 3 quadrangles are written as one of their two '
                 'triangles (measured).'),
    # Geometry
    Writer('brep', 'OpenCASCADE BREP (.brep)', '.brep', kind=GEOMETRY,
           verify='file', options=()),
    Writer('step', 'STEP (.step)', '.step', kind=GEOMETRY, verify='file',
           options=()),
    Writer('iges', 'IGES (.iges)', '.iges', kind=GEOMETRY, verify='file',
           options=()),
    Writer('xao', 'XAO (.xao)', '.xao', kind=GEOMETRY, verify='file',
           options=(),
           notes='Geometry with its physical groups, for SALOME.'),
    Writer('geo_unrolled', 'Unrolled geometry script (.geo_unrolled)',
           '.geo_unrolled', kind=GEOMETRY, verify='file', options=(),
           companions=('.xao',),
           notes='For a model built with OpenCASCADE Gmsh writes a short '
                 'script that merges the XAO it writes beside it.'),
    # Not Gmsh writers: FoamMesh's own, from the session mesh.
    Writer('openfoam', 'OpenFOAM case (polyMesh)', '', kind=FOAM,
           verify='file', options=('Mesh.SaveAll',),
           notes='The polyMesh is built from a hidden MSH 2.2 copy of the '
                 'session mesh, written for this purpose only; the .msh the '
                 'user writes is never that copy. 2D meshes may be extruded.'),
    Writer('fluent', 'Fluent mesh (.msh)', '.msh', kind=FLUENT, verify='file',
           options=(),
           notes='Written from the OpenFOAM polyMesh with foamMeshToFluent.'),
)

BY_ID = {writer.id: writer for writer in WRITERS}

#: Options F-16 names that Gmsh 4.15.2 does not have (PROBED 2026-10-09:
#: ``gmsh.option.getNumber`` raises for each).
ABSENT_WRITER_OPTIONS = {
    'Mesh.MedSingleFloat':
        'Gmsh 4.15.2 has no Mesh.MedSingleFloat; MED files are always '
        'written in double precision',
    'Mesh.StlRemoveDuplicateTriangles':
        'Mesh.StlRemoveDuplicateTriangles is only a deprecated name of '
        'Mesh.StlRemoveBadTriangles, which acts when an STL is read; STL '
        'files are written as the mesh holds them',
}

#: DP-7135. Options Gmsh 4.15.2 has, that the Gmsh FoamMesh runs was not
#: built to act on: setting one makes the write fail. They are not offered on
#: the Export page; a value that turns one on is refused with the sentence,
#: and the default (off) passes.
UNBUILT_WRITER_OPTIONS = {
    'Mesh.CgnsExportCPEX0045':
        'the Gmsh FoamMesh runs is not compiled with the CGNS CPEX0045 '
        'capability, so a CGNS file cannot be written with it (measured in '
        'the Plan 59 r3 round: Gmsh refuses the write); write CGNS without '
        'it',
}

#: Read-side options of F-16: they act when a file is read, so the Export page
#: applies them to the read-back it makes of what it wrote.
READ_OPTIONS = ('Mesh.ReadGroupsOfElements', 'Mesh.IgnorePeriodicity',
                'Mesh.IgnoreParametrization')


def writer(writer_id: str) -> Writer:
    sentence = retired(writer_id)
    if sentence:
        raise RetiredWriter(sentence)
    try:
        return BY_ID[writer_id]
    except KeyError:
        raise KeyError(f'there is no export writer called {writer_id!r}') \
            from None


def by_kind(kind: str) -> tuple[Writer, ...]:
    return tuple(item for item in WRITERS if item.kind == kind)


def writer_options(writer_id: str) -> tuple:
    """The catalogue entries a writer reads, in the catalogue's own words."""
    rows = []
    for name in writer(writer_id).options + READ_OPTIONS:
        option = catalogue.get(name)
        if option is not None:
            rows.append(option)
    return tuple(rows)


def stored_writer_values(writer_id: str, stored) -> dict:
    """DP-7136. The project's stored Gmsh options this writer reads.

    A value stored through the Generate step's Gmsh options list (say
    ``Mesh.MshFileVersion`` 2.2) is where a write of this writer starts: the
    Export page shows it and the write uses it unless the page changes it.
    """
    try:
        item = writer(writer_id)
    except KeyError:
        return {}
    wanted = set(item.options)
    values = {}
    for name, value in dict(stored or {}).items():
        name = catalogue.canonical_name(name)
        if (name in wanted and name not in UNBUILT_WRITER_OPTIONS
                and name not in ABSENT_WRITER_OPTIONS):
            values[name] = value
    return values


def all_writer_option_names() -> tuple[str, ...]:
    names: dict[str, None] = {}
    for item in WRITERS:
        for name in item.options:
            names[name] = None
    for name in READ_OPTIONS:
        names[name] = None
    return tuple(names)


# -- the mesh in hand ---------------------------------------------------------- #

@dataclass(frozen=True)
class MeshFacts:
    """What the Export page needs to know about the session mesh."""

    nodes: int = 0
    order: int = 1
    families: tuple = ()
    dimension: int = 0
    partitions: int = 0
    physical_groups: int = 0
    entities: int = 0
    #: OpenCASCADE entities in the model; ``None`` when not known.
    cad: int | None = None
    #: Plan 48 GM4. Entities that are the slave side of a periodic pair, and
    #: the pairs a publisher can name: ``{'slave', 'master', 'translation'}``
    #: by physical group name.
    periodic: int = 0
    periodic_pairs: tuple = ()
    #: ``(xmin, ymin, zmin, xmax, ymax, zmax)`` of the nodes, or ``()``.
    bounds: tuple = ()
    #: DP-7505. ``(dimension, number, name)`` of every named physical group;
    #: ``None`` when the caller did not say.
    group_names: tuple | None = None
    #: DP-7898. The named groups that lie on interior faces; ``None`` when
    #: the caller or the model does not say.
    interior_groups: tuple | None = None

    @classmethod
    def from_dict(cls, values) -> 'MeshFacts':
        values = dict(values or {})
        return cls(
            nodes=int(values.get('nodes') or 0),
            order=int(values.get('order') or 1),
            families=tuple(values.get('families') or ()),
            dimension=int(values.get('dimension') or 0),
            partitions=int(values.get('partitions') or 0),
            physical_groups=int(values.get('physical_groups') or 0),
            entities=int(values.get('entities') or 0),
            cad=(None if values.get('cad') is None else int(values['cad'])),
            periodic=int(values.get('periodic') or 0),
            periodic_pairs=tuple(dict(item) for item in
                                 values.get('periodic_pairs') or ()),
            bounds=tuple(float(v) for v in values.get('bounds') or ()),
            group_names=(
                None if values.get('group_names') is None else tuple(
                    (int(dim), int(tag), str(name))
                    for dim, tag, name in values['group_names'])),
            interior_groups=(
                None if values.get('interior_groups') is None else tuple(
                    str(name) for name in values['interior_groups'])))

    def volume_families(self) -> tuple:
        return tuple(name for name in self.families if name in VOLUME_FAMILIES)

    def surface_families(self) -> tuple:
        return tuple(name for name in self.families if name in SURFACE_FAMILIES)


def carriers(facts: MeshFacts) -> tuple:
    """The writers that carry this mesh (no refusal), by label."""
    return tuple(item for item in WRITERS
                 if item.kind in (MESH, SURFACE)
                 and not refusal(item.id, facts, _hint=False))


def refusal(writer_id: str, facts: MeshFacts, options=None,
            _hint: bool = True, convert=None, _matrix: bool = True) -> str:
    """Why *writer_id* cannot write this mesh, or ``''``.

    Asked before anything is written.  Each sentence names the writer, the
    property of the mesh it cannot carry and a way out that does not touch
    anything upstream: another format, or the Generate page's own action
    (Set order) when the user wants this format.

    Plan 48 GM4: ``convert`` is the conversion the user chose
    (:func:`conversions`); a cell the matrix marks CONVERTED is refused,
    naming the conversion, until it is chosen.
    """
    sentence = retired(writer_id)
    if sentence:
        return sentence
    item = writer(writer_id)
    options = dict(options or {})
    if item.unavailable:
        return item.unavailable
    if item.kind == GEOMETRY:
        if not facts.entities:
            return ('there is no model to write: import or build geometry '
                    'first')
        if facts.cad == 0:
            return NO_CAD
        return ''
    if not facts.nodes:
        return 'there is no mesh to write: generate one first'
    reason = scaling_refusal(options)
    if reason:
        return reason
    if item.id == 'msh':
        reason = msh_option_refusal(options)
        if reason:
            return reason
    if item.id == 'diff':
        reason = diffpack_refusal(facts)
        if reason:
            return reason
    split = options.get('Mesh.PartitionSplitMeshFiles')
    if item.id == 'msh' and _truthy(split) and facts.partitions < 2:
        return ('one file per partition was asked for and the mesh is not '
                'partitioned: partition it on the Generate page first')
    if _matrix and item.kind in (MESH, SURFACE):
        verdict = _matrix_verdict(item, facts, options, convert, _hint)
        if verdict is not None:
            return verdict
    if item.triangles_only and QUAD in facts.surface_families():
        return (f'{item.label} stores triangles only and the mesh has '
                'quadrangle faces (Gmsh writes none of them); choose '
                'STL, which splits them, or recombine off on the '
                'Generate page.')
    if item.id == 'su2' and facts.dimension == 2:
        # DP-8892. Only x and y of the points are in the file.
        from .manifest import su2_rules
        reason = su2_rules().section_problem(facts.bounds)
        if reason:
            return reason
    if item.kind == SURFACE:
        if not facts.surface_families() and not facts.volume_families():
            return (f'{item.label} stores a surface and the mesh has no '
                    'surface elements')
        if (item.id == 'x3d' and QUAD in facts.surface_families()
                and facts.order > item.limit(QUAD)):
            # DP-7669. Half of the surface would be missing from the file.
            return (f'{item.label} carries order {item.limit(QUAD)} for '
                    f'quadrangles, and this mesh is order {facts.order}: '
                    'Gmsh writes only half of each of them. Lower the order '
                    'with Set order on the Generate page, or choose STL.')
        if facts.order > item.limit(TRI) and item.tet_order < 3:
            return (f'{item.label} carries order {item.limit(TRI)} for '
                    f'triangles, and this mesh is order {facts.order}. '
                    'Lower the order with Set order on the Generate page, '
                    'or choose another format.')
        return ''
    if item.only_volume_families is not None:
        volume = facts.volume_families()
        wrong = [name for name in volume if name not in item.only_volume_families]
        if wrong or not volume:
            what = ', '.join(wrong) if wrong else 'no volume elements'
            return (f'{item.label} stores structured blocks of '
                    f'{" and ".join(item.only_volume_families)} only, and the '
                    f'mesh has {what}; Gmsh writes an empty file for it')
        if item.id == 'p3d' and facts.cad == 0:
            # Plan 42 SG15 (closing round 2026-10-12, measured on Gmsh
            # 4.15.2): the Plot3D writer saves the model's structured
            # (transfinite) volumes and warns "No structured grids to save"
            # for anything else.  A mesh read from a file has no such record,
            # so a hexahedral .msh opened in the session writes an empty file
            # (a box generated and written in the same model writes 9062
            # bytes; the same box written to .msh, opened and written writes
            # 0).
            return (f'{item.label} is written only for structured blocks '
                    'Gmsh generated in the same model, and the open session '
                    'holds a mesh read from a file, which has none (Gmsh '
                    'writes an empty file); write MSH, VTK or another format '
                    'instead')
    if item.kind in (FOAM, FLUENT):
        if not facts.volume_families() and facts.dimension >= 3:
            return 'the mesh has no volume cells to write as a case'
        return matrix_refusal(item, facts, options, convert) if _matrix else ''
    families = facts.volume_families() or facts.surface_families()
    limit = min((item.limit(name) for name in families), default=3)
    if facts.order > limit:
        limited = [name for name in families if item.limit(name) < facts.order]
        others = [other.label for other in (carriers(facts) if _hint else ())
                  if other.id != item.id and other.kind == MESH][:4]
        hint = (f' Formats that carry order {facts.order}: '
                f'{", ".join(others)}.' if others else '')
        return (f'{item.label} carries order {limit} for '
                f'{" and ".join(limited or families)}, and this mesh is '
                f'order {facts.order}.{hint} Lower the order with Set order '
                'on the Generate page, or choose another format.')
    return ''


# -- the .msh the user chose (Plan 48 GM4, D1) ---------------------------------- #

#: The versions the .msh writer offers: Mesh.MshFileVersion and the label. 3.0
#: and 4.0 were accepted by the run and hidden from this list until Plan 48.
MSH_VERSIONS = ((4.1, '4.1'), (4.0, '4.0'), (3.0, '3.0'), (2.2, '2.2'),
                (1.0, '1'))


def _number(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _truthy(value) -> bool:
    return bool(_number(value))


@dataclass(frozen=True)
class MshChoice:
    """What the user chose for the ``.msh`` on Export, as Gmsh will write it.

    The user's file is written exactly like this and never silently replaced
    (D1).  Combinations Gmsh 4.15.2 does not honour -- it writes another
    version or an unreadable file without a word -- are refused with the
    measured reason (``fragments/gm4/matrix/msh-options-probe.json``).
    """

    version: float = 4.1
    binary: bool = False
    save_all: bool = False
    parametric: bool = False
    split: bool = False

    @classmethod
    def from_options(cls, options) -> 'MshChoice':
        values = dict(options or {})
        return cls(
            version=_number(values.get('Mesh.MshFileVersion'), 4.1),
            binary=_truthy(values.get('Mesh.Binary')),
            save_all=_truthy(values.get('Mesh.SaveAll')),
            parametric=_truthy(values.get('Mesh.SaveParametric')),
            split=_truthy(values.get('Mesh.PartitionSplitMeshFiles')))

    @property
    def label(self) -> str:
        name = dict(MSH_VERSIONS).get(self.version, f'{self.version:g}')
        return f'MSH {name}' + (' binary' if self.binary else ' ASCII')

    @property
    def row(self) -> str:
        """The row of the target matrix this choice reads."""
        return f'msh-{self.version:.1f}' + ('-binary' if self.binary else '')

    def refusal(self) -> str:
        if self.version == 1.0:
            if self.binary:
                return ('MSH 1 has no binary form: Gmsh 4.15.2 ignores the '
                        'version and writes a binary MSH 2.2 file instead '
                        '(measured). Write MSH 1 as ASCII, or choose MSH 2.2 '
                        'or 4.1 for binary.')
            if self.parametric:
                return ('Gmsh 4.15.2 writes MSH 1 with parametric '
                        'coordinates into a file it cannot read back '
                        '(measured: "Wrong node index"). Switch '
                        'SaveParametric off, or choose MSH 2.2 or newer.')
            if self.split:
                return ('Gmsh 4.15.2 writes the files of a partitioned mesh '
                        'as MSH 2.2 whatever version is chosen (measured), '
                        'so MSH 1 is not written one file per partition. '
                        'Choose MSH 2.2 or 4.1, or switch the split off.')
        if self.version == 4.0 and self.binary:
            return ('Gmsh 4.15.2 writes MSH 4.0 only as ASCII ("Can only '
                    'write MSH 4.0 format in ASCII mode"). Choose ASCII, or '
                    'MSH 4.1 for a binary file.')
        if self.version not in dict(MSH_VERSIONS):
            return (f'Gmsh 4.15.2 writes MSH versions '
                    f'{", ".join(name for _v, name in MSH_VERSIONS)}; '
                    f'{self.version:g} is not one of them.')
        return ''


#: DP-9053. The factors a file can be written with.
SCALING_RANGE = (1e-9, 1e9)


def scaling_refusal(options) -> str:
    """Why the mesh cannot be written with this ``Mesh.ScalingFactor``, or ''.

    MEASURED: with 0 every point of the file is at 0 0 0, a negative factor
    turns the cells inside out, and the read-back counts still agree.
    """
    raw = dict(options or {}).get('Mesh.ScalingFactor')
    if raw is None or str(raw).strip() == '':
        return ''
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return ''                       # said by the check of the option
    low, high = SCALING_RANGE
    if low <= value <= high:
        return ''
    return (f'Scaling factor {value:g} cannot be used: give a number from '
            f'{low:g} to {high:g}. With 0 every point of the file is at '
            '0 0 0, and a negative factor turns the cells inside out.')


def msh_option_refusal(options) -> str:
    """Why Gmsh would not honour these ``.msh`` options as chosen, or ``''``."""
    return MshChoice.from_options(options).refusal()


def msh_choice_drops(options) -> list:
    """What the chosen ``.msh`` options lose, beyond the matrix (measured).

    The matrix rows are measured with Gmsh's defaults; these are the extra
    losses of an option, from ``fragments/gm4/matrix/msh-options-probe.json``.
    """
    choice = MshChoice.from_options(options)
    drops = []
    if choice.save_all and choice.version <= 2.2:
        drops.append(f'{choice.label} with "Save all elements" is written '
                     'without the physical group names (kept in MSH 3.0 and '
                     'newer)')
    return drops


# -- the unit pins (Plan 48 GM4, D2) --------------------------------------------- #

PIN_UNIT, PIN_SCALING = 'Geometry.OCCTargetUnit', 'Geometry.OCCScaling'
#: What FoamMesh sets before every CAD import (``execution.importer_option_rows``).
PIN_DEFAULTS = {PIN_UNIT: 'M', PIN_SCALING: 1.0}
#: DP-7167. Why the import scaling pin takes no other value than 1.
SCALING_HELD_NOTE = catalogue.SCALING_HELD_NOTE     # DP-7192: one wording
SET_BY_FOAMMESH = 'set by FoamMesh'
SET_BY_USER = 'set by you'
SET_BY_STARTUP = 'set by your start-up defaults'
#: Metres in one model unit, for the units OpenCASCADE's target unit names.
UNIT_METRES = {'M': 1.0, 'MM': 1e-3, 'CM': 1e-2, 'DM': 1e-1, 'KM': 1e3,
               'UM': 1e-6, 'IN': 0.0254, 'FT': 0.3048, 'YD': 0.9144,
               'MI': 1609.344}


def unit_pin_rows(overrides, startup=None) -> list:
    """The two pins as the Export page shows them.

    ``overrides`` is the project's stored ``{option: value}``; ``startup`` the
    start-up defaults.  A pin nobody changed reads *set by FoamMesh*; one in
    the project reads *set by you* and is unlocked.
    """
    overrides = dict(overrides or {})
    startup = dict(startup or {})
    rows = []
    # DP-9478. Locked in this project over a unit of the start-up defaults:
    # `with_unit_pins` then stores the unit alone.
    locked = (PIN_SCALING not in overrides
              and overrides.get(PIN_UNIT) == PIN_DEFAULTS[PIN_UNIT]
              and startup.get(PIN_UNIT) not in (
                  '', None, PIN_DEFAULTS[PIN_UNIT]))
    for name in (PIN_UNIT, PIN_SCALING):
        default = PIN_DEFAULTS[name]
        if locked:
            state, value = SET_BY_FOAMMESH, default
        elif name in overrides:
            state, value = SET_BY_USER, overrides[name]
        elif name in startup and startup[name] not in ('', None):
            state, value = SET_BY_STARTUP, startup[name]
        else:
            state, value = SET_BY_FOAMMESH, default
        rows.append({'name': name, 'value': value, 'default': default,
                     'state': state, 'unlocked': state != SET_BY_FOAMMESH})
    return rows


def with_unit_pins(overrides, *, unlock: bool, unit=None, scaling=None,
                   startup=None) -> dict:
    """The stored options with the pins locked, or unlocked at a value.

    Locked removes both options, so FoamMesh's own pin applies again (a unit
    of the start-up defaults, *startup*, is answered by a row of its own); unlocked
    stores both (the current value, or the default, or the one given), checked
    by the catalogue like any other option.
    """
    mapping = dict(overrides or {})
    if not unlock:
        mapping.pop(PIN_UNIT, None)
        mapping.pop(PIN_SCALING, None)
        if (startup or {}).get(PIN_UNIT) not in (
                '', None, PIN_DEFAULTS[PIN_UNIT]):
            # DP-9478. Taking the row out gave the unit back to the defaults.
            mapping[PIN_UNIT] = PIN_DEFAULTS[PIN_UNIT]
        return mapping
    unit_value = str(unit if unit is not None else mapping.get(
        PIN_UNIT, PIN_DEFAULTS[PIN_UNIT])).strip()
    scale_value = scaling if scaling is not None else mapping.get(
        PIN_SCALING, PIN_DEFAULTS[PIN_SCALING])
    if not unit_value:
        raise catalogue.OptionRefusal('the target unit cannot be empty')
    scale = catalogue.parse_value(PIN_SCALING, scale_value)
    if not float(scale) > 0:
        raise catalogue.OptionRefusal('the import scaling must be above zero')
    if float(scale) != 1.0:
        # DP-7167. The value was stored and never applied: the runner sets
        # Geometry.OCCScaling to 1 before every CAD import (DP-631), and the
        # files are written at the target unit alone. MEASURED in the manual
        # round (lane N4): 0.5 and 2 meshed exactly as 1, 4,712 cells each.
        raise catalogue.OptionRefusal(SCALING_HELD_NOTE)
    mapping[PIN_UNIT] = catalogue.parse_value(PIN_UNIT, unit_value)
    mapping[PIN_SCALING] = scale
    return mapping


#: DP-6580. What the ledger says of an unlocked target unit: the model stays
#: in metres while meshing (mirrored in ``runner_v1.UNIT_HELD_NOTE``).
UNIT_HELD_NOTE = ('the model is meshed in metres, so every size applies as '
                  'given; the files written for you are scaled to %(unit)s')


def metres_per_unit(overrides, startup=None) -> float | None:
    """Metres in one unit of the files the pins ask for; ``None`` when unknown.

    DP-6580. Gmsh meshes the model in metres whatever the pins say; this is
    the unit the user's own files are written in.
    """
    unit = str(unit_pin_rows(overrides, startup)[0]['value']).strip().upper()
    return UNIT_METRES.get(unit)


# -- the measured target matrix (Plan 48 GM4, §4.9.1) ---------------------------- #

SUPPORTED, CONVERTED, REFUSED = 'SUPPORTED', 'CONVERTED', 'REFUSED'
MATRIX_FILE = 'target-matrix.json'

#: The conversions a CONVERTED cell can name, each validated on its own.
CONVERSIONS = {
    'first_order_copy': (
        'Write a first-order copy',
        'The file holds the corner nodes of every element (order 1), made on '
        'a copy for this write. The mesh in the session and your .msh keep '
        'their order.'),
    'extrude_2d': (
        'Extrude the 2D mesh one cell',
        'A polyMesh is three-dimensional: the 2D mesh is extruded one cell '
        'thick between two empty patches. The 2D mesh itself is unchanged.'),
    'cyclic_patches': (
        'Publish the periodic pairs as cyclic patches',
        'Each periodic pair of the mesh becomes a matched pair of cyclic '
        'patches carrying the translation.'),
}

#: What the first-order copy leaves out (GM4.matrix_page).
MID_EDGE_DROP = 'the mid-edge nodes'

_matrix_cache: dict = {}


def matrix_paths() -> list:
    """Where the matrix is looked for: the shipped resource, then the evidence."""
    import os

    found = []
    override = os.environ.get('FOAMMESH_TARGET_MATRIX')
    if override is not None:
        return [Path(override)] if override else []
    try:
        from resources import resource
        found.append(Path(resource.file('gmsh/' + MATRIX_FILE)))
    except Exception:                                        # noqa: BLE001
        pass
    root = Path(__file__).resolve().parents[4]
    found.append(root / 'plans' / 'evidence' / 'plan48' / MATRIX_FILE)
    return found


#: DP-7898. The table was measured on a test box: what it says names the
#: groups of that box and counts its elements, never those of the mesh here.
INTERIOR_DROP = ('a named group on interior faces, if the mesh has one, is '
                 'not a boundary patch of the polyMesh')
_BOX_INTERIOR = re.compile(r'physical group \S+ lies on interior faces and is '
                           r'not a boundary patch of the polyMesh')
_BOX_MARKER = re.compile(r'\d+ boundary elements in index \d+ '
                         r'\(Marker = [^)]*\)\.?')


def _without_the_boxes_names(document: dict) -> dict:
    for row in (document.get('rows') or {}).values():
        for cell in (row.get('cells') or {}).values():
            if cell.get('drops'):
                cell['drops'] = list(dict.fromkeys(
                    _BOX_INTERIOR.sub(INTERIOR_DROP, str(drop))
                    for drop in cell['drops']))
            if cell.get('reason'):
                cell['reason'] = _BOX_MARKER.sub(
                    'it does not take the boundary elements.',
                    str(cell['reason']))
    return document


def load_matrix(path=None, *, refresh: bool = False) -> dict:
    """The measured matrix, or ``{}`` when none is on disk."""
    key = str(path) if path else ''
    if not refresh and key in _matrix_cache:
        return _matrix_cache[key]
    document: dict = {}
    for candidate in ([Path(path)] if path else matrix_paths()):
        try:
            if candidate.is_file():
                document = _without_the_boxes_names(
                    json.loads(candidate.read_text(encoding='utf-8')))
                document['_path'] = str(candidate)
                break
        except (OSError, ValueError):
            continue
    _matrix_cache[key] = document
    return document


def clear_matrix_cache() -> None:
    _matrix_cache.clear()


def family_name(facts: MeshFacts) -> str:
    families = facts.volume_families() if facts.dimension >= 3 \
        else facts.surface_families()
    if not families:
        return ''
    return families[0] if len(families) == 1 else 'mixed'


def order_bucket(order: int) -> str:
    return '1' if order <= 1 else '2' if order == 2 else '3-10'


def mesh_class(facts: MeshFacts) -> dict | None:
    """The cell coordinates of this mesh in the matrix, or ``None``."""
    family = family_name(facts)
    if facts.dimension not in (2, 3) or not family:
        return None
    return {'dimension': facts.dimension, 'family': family,
            'order': order_bucket(facts.order),
            'partitioned': bool(facts.partitions),
            'periodic': bool(facts.periodic)}


def cell_key(cell_class: dict) -> str:
    return '|'.join((str(cell_class['dimension']), cell_class['family'],
                     cell_class['order'], str(int(cell_class['partitioned'])),
                     str(int(cell_class['periodic']))))


def row_id(item: Writer, options=None) -> str:
    return MshChoice.from_options(options).row if item.id == 'msh' else item.id


@dataclass(frozen=True)
class Cell:
    """One cell of the target matrix."""

    state: str
    reason: str = ''
    #: what the file loses on the way (stated to the user, never silent).
    drops: tuple = ()
    #: the conversions that must be chosen (CONVERTED only).
    conversions: tuple = ()
    evidence: str = ''


#: Text the measuring run printed that says nothing about the format: the WSL
#: launcher's warning, and the measuring command line with its paths.
_NOISE = re.compile(r"\s*Warning : Skipping unknown option '-noenv'\.?")
_COMMAND = re.compile(r"\s*Command '\[.*", re.DOTALL)
_PATH = re.compile(r"(?:/mnt/|/home/|/tmp/|[A-Za-z]:[\\/])[^\s'\",]*")
#: Signs that the measuring script itself failed (DP-5745), not the writer.
_MEASURING_FAILED = ('measure_case.py", line', 'Traceback (most recent call last)',
                     '[Errno ')


def measuring_failed(reason: str) -> bool:
    """True when a cell's reason is the measuring script's own failure, so
    the cell was never measured and the writer limits answer (DP-5745)."""
    return any(sign in reason for sign in _MEASURING_FAILED)


def plain_reason(reason: str) -> str:
    """A measured reason as the Export page shows it (DP-5745): without the
    launcher's warning, the measuring command line or any local path, each
    distinct part once."""
    parts = []
    for part in reason.split(' | '):
        part = _COMMAND.sub('', _NOISE.sub('', part))
        part = _PATH.sub('', part)
        part = re.sub(r'no census \(exit (-?\d+)\)', r'Gmsh stopped (exit \1)',
                      part)
        part = re.sub(r'^crash \(exit (-?\d+)\)',
                      r'Gmsh stopped with an error (exit \1)', part)
        part = ' '.join(part.split()).strip(' :;|')
        if part and part not in parts:
            parts.append(part)
    return '; '.join(parts)


#: DP-7505. What the matrix says of group names, and whose names those are:
#: of the cells, of the boundaries (dimensions of the group, from the mesh's).
_GROUP_DROPS = {
    'physical group names are not in the file': (0, -1, -2, -3),
    'physical group names of the cells are not in the file': (0,),
    'physical group names of the boundaries are not in the file': (-1, -2, -3),
}


def _named_drops(drops, facts: MeshFacts) -> list:
    """The drops of a cell, with the group names of the mesh in hand."""
    said = []
    for drop in drops:
        steps = _GROUP_DROPS.get(drop)
        if steps is not None and facts.group_names is not None:
            names = sorted({name for dim, _tag, name in facts.group_names
                            if dim - facts.dimension in steps})
            if not names:
                continue
            more = len(names) - 12
            shown = ', '.join(names[:12]) + (
                f' and {more} more' if more > 0 else '')
            drop = f'physical group names ({shown}) are not in the file'
        if drop == INTERIOR_DROP and facts.interior_groups is not None:
            continue                         # `_interior_drops` names them
        said.append(drop)
    return said


def _interior_drops(item: Writer, facts: MeshFacts) -> list:
    """DP-7898. The groups of this mesh a polyMesh has no patch for: a patch
    is made of the faces with one cell, whatever the kind of mesh."""
    names = facts.interior_groups if item.kind in (FOAM, FLUENT) else None
    if not names:
        return []
    more = len(names) - 12
    shown = ', '.join(names[:12]) + (f' and {more} more' if more > 0 else '')
    lie = 'lies on interior faces and is' if len(names) == 1 else \
        'lie on interior faces and are'
    return [f'{shown} {lie} not in the boundary of the polyMesh']


def _shared_number_drops(facts: MeshFacts) -> list:
    """DP-7505. A UNV file holds one name per group number: a boundary with
    the number of a volume comes back under the name of the volume."""
    held = {tag: name for dim, tag, name in facts.group_names or ()
            if dim == facts.dimension}
    lost = sorted({f'{name} (number {tag}, as {held[tag]})'
                   for dim, tag, name in facts.group_names or ()
                   if dim < facts.dimension and tag in held})
    return ['physical group names that share their number with a group of '
            'cells are not in the file: ' + names_text(lost)] if lost else []


def cell_for(item: Writer, facts: MeshFacts, options=None) -> Cell | None:
    """The measured cell for this writer and this mesh, or ``None``."""
    cell_class = mesh_class(facts)
    if cell_class is None:
        return None
    row = (load_matrix().get('rows') or {}).get(row_id(item, options))
    if not row:
        return None
    cells = row.get('cells') or {}
    raw = None
    if (cell_class['family'] == 'mixed' and cell_class['dimension'] == 3
            and PYRAMID not in facts.families):
        # DP-7507. "mixed" was measured on meshes with pyramids, the one cell
        # UNV cannot hold; layers on tetrahedra have none and come back whole.
        raw = cells.get(cell_key({**cell_class, 'family': 'mixed-no-pyramid'}))
    raw = raw or cells.get(cell_key(cell_class))
    if not raw or measuring_failed(str(raw.get('reason') or '')):
        return None
    return Cell(state=str(raw.get('state') or ''),
                reason=plain_reason(str(raw.get('reason') or '')),
                drops=tuple(_named_drops(raw.get('drops') or (), facts)),
                conversions=tuple(raw.get('conversions') or ()),
                evidence=str(raw.get('evidence') or ''))


#: DP-7134. The matrix's family names as a sentence names a mesh.
_KIND_WORDS = {
    'mixed': 'with more than one element family (a layered mesh, for one)',
    'tetrahedron': 'of tetrahedra', 'hexahedron': 'of hexahedra',
    'prism': 'of prisms', 'triangle': 'of triangles',
    'quadrangle': 'of quadrangles',
}


def measured_refusal(item: Writer, facts: MeshFacts, reason: str) -> str:
    """DP-7134. A REFUSED matrix cell, said as the refusal before a write.

    MEASURED in the Plan 59 r3 manual round (lane N5, elbow with layers):
    every I-DEAS Universal write answered "Gmsh cannot read the file back:
    Gmsh stopped (exit -11)". That sentence is the matrix's measurement of
    this format on a mesh of this kind, given *before* anything is written;
    shown bare it read as a crash of the write the user just asked for.
    """
    if not reason:
        return f'{item.label} cannot carry this mesh'
    cell_class = mesh_class(facts) or {}
    kind = _KIND_WORDS.get(str(cell_class.get('family') or ''), 'of this kind')
    if cell_class.get('family') == 'mixed' and PYRAMID in facts.families:
        kind = 'with more than one element family, pyramids among them'
    dimension = cell_class.get('dimension')
    shape = f'{dimension}D ' if dimension in (2, 3) else ''
    # The measured reason stays its own sentence, as the matrix wrote it:
    # the matrix text is what the user (and the gm4 matrix tests) can find.
    measured = reason.strip()
    if not measured.endswith(('.', '!', '?')):
        measured += '.'
    return (f'{item.label} is not written for a {shape}mesh {kind}. '
            f'Measured with Gmsh 4.15.2 writing one to this format: '
            f'{measured} Nothing was written; choose another format.')


def _matrix_verdict(item: Writer, facts: MeshFacts, options, convert,
                    hint) -> str | None:
    """What the matrix says for a file writer: ``''`` (write it), a refusal, or
    ``None`` when it has no cell for this mesh (the writer limits answer).

    The writer limits keep their wording where they also refuse, so the
    sentence the user reads names the order the format carries.
    """
    cell = cell_for(item, facts, options)
    if cell is None:
        return None
    legacy = refusal(item.id, facts, options, hint, _matrix=False)
    if cell.state == SUPPORTED:
        # The matrix can only tighten a writer limit that was measured live
        # (an element-order ceiling, Plot3D's structured blocks, the session
        # holding a mesh read from a file): its read-back counts elements and
        # cannot show that the order or the blocks survived, so a limit the
        # writer rules state stays.
        return legacy
    if cell.state == REFUSED:
        return legacy or measured_refusal(item, facts, cell.reason)
    chosen = {convert} if isinstance(convert, str) else set(convert or ())
    missing = [name for name in cell.conversions if name not in chosen]
    if not missing:
        return ''
    labels = ' and '.join(f'"{CONVERSIONS[name][0]}"' for name in missing)
    return (legacy or cell.reason or f'{item.label} cannot take this mesh as '
            'it is') + (f' Choose {labels} to write it; your mesh and your '
                        '.msh stay as they are.')


def matrix_refusal(item: Writer, facts: MeshFacts, options=None,
                   convert=None) -> str:
    """Why the matrix refuses this write, or ``''`` (SUPPORTED, or CONVERTED
    and the conversion chosen)."""
    cell = cell_for(item, facts, options)
    if cell is None or cell.state == SUPPORTED:
        return ''
    if cell.state == REFUSED:
        return measured_refusal(item, facts, cell.reason)
    chosen = {convert} if isinstance(convert, str) else set(convert or ())
    missing = [name for name in cell.conversions if name not in chosen]
    if not missing:
        return ''
    labels = ' and '.join(f'"{CONVERSIONS[name][0]}"' for name in missing)
    return (cell.reason or f'{item.label} cannot take this mesh as it is') + \
        f' Choose {labels} to write it; your mesh and your .msh stay as they are.'


def conversions(item: Writer, facts: MeshFacts, options=None) -> list:
    """The conversions this write needs, ``[{id, label, description}]``."""
    cell = cell_for(item, facts, options)
    if cell is None or cell.state != CONVERTED:
        return []
    return [{'id': name, 'label': CONVERSIONS[name][0],
             'description': CONVERSIONS[name][1]} for name in cell.conversions]


def stated_drops(item: Writer, facts: MeshFacts, options=None) -> list:
    """What this write loses on a mesh of this kind, in sentences."""
    cell = cell_for(item, facts, options)
    drops = list(cell.drops) if cell is not None else []
    # DP-5729: a write that needs the first-order copy loses the mid-edge
    # nodes; the measured cells list only what the copy's write lost
    if (cell is not None and 'first_order_copy' in cell.conversions
            and not any('mid-edge' in drop for drop in drops)):
        drops.insert(0, MID_EDGE_DROP)
    if item.id == 'msh':
        drops += msh_choice_drops(options)
    if item.id == 'unv':
        drops += _shared_number_drops(facts)
    drops += _interior_drops(item, facts)
    return drops


def option_values(writer_id: str, raw: dict | None) -> dict:
    """The values to hand Gmsh for the options of one export, each checked.

    Raises :class:`catalogue.OptionRefusal` for a value Gmsh would silently
    rewrite; names the writer does not read are refused too, so a value the
    user set never disappears on its way to Gmsh.
    """
    item = writer(writer_id)
    allowed = set(item.options) | set(READ_OPTIONS)
    values: dict = {}
    for name, value in dict(raw or {}).items():
        if name in ABSENT_WRITER_OPTIONS:
            raise catalogue.OptionRefusal(ABSENT_WRITER_OPTIONS[name])
        if name in UNBUILT_WRITER_OPTIONS:
            if _truthy(value):
                raise catalogue.OptionRefusal(UNBUILT_WRITER_OPTIONS[name])
            continue
        if name not in allowed:
            raise catalogue.OptionRefusal(
                f'{item.label} does not read {name}')
        values[name] = catalogue.parse_value(name, value)
    reason = scaling_refusal(values)
    if reason:
        raise catalogue.OptionRefusal(reason)
    return values


def output_paths(writer_id: str, path, options=None,
                 partitions: int = 0) -> tuple:
    """Every file one write creates, given the name the user chose."""
    from pathlib import Path

    item = writer(writer_id)
    base = str(path)
    if (item.id == 'msh' and partitions
            and float((options or {}).get('Mesh.PartitionSplitMeshFiles')
                      or 0)):
        # DP-7816. MEASURED (4.15.2): <name>_1.msh to <name>_N.msh, and no
        # file of the chosen name.
        chosen = Path(base)
        return tuple(str(chosen.with_name(f'{chosen.stem}_{part}'
                                          f'{chosen.suffix}'))
                     for part in range(1, int(partitions) + 1))
    if item.id == 'celum':
        return tuple(base + suffix for suffix in item.companions)
    if item.id == 'geo_unrolled':
        return (base, base + '.xao')
    return (base,)


def _other_size(item, expected: dict, found: dict, cells=True) -> list:
    """DP-9464. The cells are all there: whether they still have the size and
    the side they had. The file can be in another unit than the mesh."""
    want, got = (dict(one.get('measured') or {}) for one in (expected, found))
    if not want or not got:
        return []
    unit = float(expected.get('scale') or 1.0)

    def off(mine, theirs, power):
        """By how much of itself a size differs, in the nearer unit."""
        return min(abs(theirs / mine / scale - 1)
                   for scale in (1.0, unit ** power)) if mine else 0.0

    problems = []
    if cells:
        turned = [sum(int(row[1]) for row in (one.get('cells') or {}).values())
                  for one in (want, got)]
        if turned[1] > turned[0]:
            problems.append(
                f'{item.label}: {turned[1]:,} cells are inside out in the '
                f'file and {turned[0]:,} in the mesh')
        whole = [sum(row[0] for row in (one.get('cells') or {}).values())
                 for one in (want, got)]
        if off(*whole, 3) > 1e-4:
            problems.append(
                f'{item.label}: the cells of the file fill {whole[1]:.6g}, '
                f'those of the mesh {whole[0] * unit ** 3:.6g}')
        least = want.get('least') or 0.0, got.get('least') or 0.0
        if not problems and least[0] > 0 and off(*least, 3) > 0.5:
            problems.append(
                f'{item.label}: the smallest cell of the file is '
                f'{least[1]:.3g}, that of the mesh '
                f'{least[0] * unit ** 3:.3g}')
    mine, theirs = want.get('areas') or {}, got.get('areas') or {}
    # A format that keeps no names is compared over all surfaces at once, if
    # it has them all.
    names = sorted(name for name in mine if name and name in theirs)
    if not names and found.get('surface_elements') == expected.get(
            'surface_elements'):
        names = [name for name in mine if not name and name in theirs]
    names = [name for name in names
             if off(mine[name], theirs[name], 2) > 1e-3]
    for name in names[:3]:
        problems.append(
            f'{item.label}: the area of {name or "the surfaces"} is '
            f'{theirs[name]:.6g} in the file and '
            f'{mine[name] * unit ** 2:.6g} in the mesh')
    return problems


def compare(writer_id: str, expected: dict, found: dict) -> list:
    """Problems between the mesh and a written file read back.

    ``expected``: ``nodes`` and ``volume`` (Gmsh element type -> count) of
    what the writer was given.  ``found``: the census of the file.  Empty
    list means that they agree, and the sizes with them.
    """
    item = writer(writer_id)
    problems = []
    if item.verify == 'file':
        return problems
    if item.kind == SURFACE:
        key = 'surface_triangles' if item.id == 'stl' else 'surface_elements'
        want = int(expected.get(key) or expected.get('surface_elements') or 0)
        got = int(found.get('surface_elements') or 0)
        if want and got != want:
            problems.append(f'{item.label}: {got} surface elements read '
                            f'back, {want} written')
        return problems or _other_size(item, expected, found, cells=False)
    nodes_got = found.get('nodes')
    if nodes_got is not None and nodes_got < int(expected.get('nodes') or 0):
        problems.append(f'{item.label}: {nodes_got} nodes read back, '
                        f'{expected.get("nodes")} written')
    if item.verify == 'gmsh':
        want = {int(k): int(v) for k, v in (expected.get('volume') or {}).items()}
        got = {int(k): int(v) for k, v in (found.get('by_type') or {}).items()
               if int(k) in want}
        if want != got:
            problems.append(f'{item.label}: element counts read back {got}, '
                            f'written {want}')
        else:
            # MEASURED (4.15.2): Gmsh reads the corners of a Diffpack
            # hexahedron or prism in another order than it writes them.
            problems += _other_size(item, expected, found, cells=(
                item.id != 'diff' or set(want) <= {4, 11, 29}))
    elif found.get('elements') is not None and expected.get('cells') is not None:
        if int(found['elements']) != int(expected['cells']):
            problems.append(f'{item.label}: {found["elements"]} elements read '
                            f'back, {expected["cells"]} written')
    return problems
