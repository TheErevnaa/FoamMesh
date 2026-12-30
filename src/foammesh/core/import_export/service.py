"""One staged, history-recording service boundary for every export format."""
from __future__ import annotations

import hashlib
import shutil
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from foammesh.core.case import record_artifact_event
from foammesh.core.export import ExportFormat, capability, list_formats, readiness
from foammesh.core.export import gmsh_export as _gmsh
from foammesh.core.export import cgns_export as _cgns
# ``POLY_MESH_FILES`` is re-exported under its own name on purpose: DP-266
# wrote the list here, and the fault its Left standing named was that
# ``validate_case`` did not know it.  The list moved next to that verdict in
# ``core/export/openfoam.py`` -- this module already imports that one, so the
# reverse import would have been a cycle -- and every reader that learned the
# name here still reads the one list rather than a second copy that can drift.
from foammesh.core.export.openfoam import (
    POLY_MESH_FILES as POLY_MESH_FILES,
    missing_poly_mesh_files as missing_poly_mesh_files,
    validate_case,
)
from foammesh.core.export.msh_interchange import (
    MshInterchangeError, write_msh_interchange)
from foammesh.core.export.source_mesh import msh_problems
from foammesh.core.export.vtk_export import (
    load_case_blocks, load_case_dataset, native_vtu_problems, read_vtu_counts,
    vtu_problems, write_vtu,
)
from foammesh.core.format_registry import format_spec
from foammesh.core.import_export.case_mesh import (
    changed_note, changed_run, file_digest, mesh_changed_after,
    msh_file_format, region_cells)
from foammesh.core.quantities import count_text, names_text
from foammesh.support import long_paths
from foammesh.support.utils import replace_retrying


FLUENT_EXPORT_UTILITY = 'foamMeshToFluent'
FORMAT_CONVERT_UTILITY = 'foamFormatConvert'

#: The formats the export page offers that are written by converting the
#: accepted Gmsh run's own ``mesh.msh``: ``entry_id -> (registry id, suffix)``.
#:
#: Plan 31 FC-F, ledger row ``export-formats-unexposed``. FC-A measured that
#: the Gmsh writer keeps every physical group name in MED, CGNS and UNV, and
#: qualified that against the writer. It could not be asked for from the
#: product: ``ExportPage.MESH_FORMATS`` listed five ids and none of these was
#: one of them.
#:
#: The source is the run's ``.msh`` and not this case's ``constant/polyMesh``,
#: and that is a measurement rather than a preference. MEASURED 2026-09-06 on
#: ``tests/fixtures/cases/single_hex``, whose ``polyMesh/boundary`` names one
#: patch ``walls``: the existing ``case.export.gmsh`` route -- polyMesh, to a
#: VTK dataset, to a legacy ``.vtk``, to Gmsh -- produced a ``.msh`` of 8
#: nodes, 1 hexahedron and **zero physical groups**. That is the same loss
#: FC-A refused ``.vtk`` as a writer target for, so a MED derived that way
#: would carry no patch identity either. The accepted run's ``mesh.msh`` does
#: carry it, which is why it is what gets converted. See DP-23.
GMSH_CONVERSION_FORMATS = {
    'med': ('mesh.med.export', '.med'),
    'unv': ('mesh.unv.export', '.unv'),
    'cgns': ('mesh.cgns.gmsh.export', '.cgns'),
}

#: Why the Gmsh conversion route cannot be offered for a case that has no
#: accepted Gmsh run. A snappyHexMesh case never has one, and this is the
#: sentence its export page shows rather than a bare "not available".
NO_ACCEPTED_RUN = (
    'this format is written by converting the mesh the accepted Gmsh run '
    'produced, and this case has no accepted Gmsh run to convert')

#: DP-5753. Plan 28: SU2 is produced only on the Gmsh route. The sentence an
#: SU2 refusal starts with, at every entry; the clause after it says what
#: this case's mesh is instead.
SU2_GMSH_ONLY = 'SU2 is exported only on the Gmsh route'
SU2_MESH_WITH_GMSH = 'Mesh the case with Gmsh to export SU2.'

#: The producers the run manifests and the case sidecar record, by the
#: engine that meshed: a parallel snappyHexMesh run ends in reconstructPar.
def _route_engine(producer) -> str:
    """The engine id behind a recorded producer, or ``''`` if unknown."""
    producer = str(producer)
    if producer == 'reconstructPar':
        return 'snappy'
    return producer if producer in ('snappy', 'gmsh') else ''


def _route_name(producer) -> str:
    """The mesher's name for a recorded producer, or ``''`` if unknown.

    DP-6452 (DP-226). The name comes from the one naming rule, not from a
    second table here.
    """
    engine = _route_engine(producer)
    if not engine:
        return ''
    from foammesh.core.naming import humanise_option
    return humanise_option(engine)


def _su2_refusal(clause: str) -> str:
    return f'{SU2_GMSH_ONLY}, and {clause}. {SU2_MESH_WITH_GMSH}'


def _poly_mesh_producer(case: Path) -> str:
    """Which route the case sidecar says wrote ``constant/polyMesh``, or ``''``.

    DP-5753. Every route that writes the case's polyMesh records itself in the
    sidecar (``generated_by`` ``gmsh:<run>``, ``snappy:<stage>``,
    ``reconstructPar:<stage>``; an import is ``mesh_external``), with the
    mesh's fingerprint. The record is believed only while the fingerprint is
    still the mesh on disk; anything else -- no sidecar, a stale record, a
    producer this does not know -- answers ``''`` and leaves the decision to
    the run manifests.
    """
    try:
        from foammesh.core.case.model import (
            WorkflowMode, fingerprint_poly_mesh, load_case_metadata)
        metadata = load_case_metadata(case)
        if metadata.mesh_fingerprint is None:
            return ''
        if fingerprint_poly_mesh(case / 'constant' / 'polyMesh') != \
                metadata.mesh_fingerprint:
            return ''
    except Exception:                                        # noqa: BLE001
        return ''
    if metadata.workflow is WorkflowMode.MESH_EXTERNAL:
        return 'external'
    producer = str((metadata.provenance or {}).get('generated_by') or '')
    return producer.split(':', 1)[0] if ':' in producer else ''


#: The notes of the FoamMesh file entry of a case meshed for SU2 (R16): the
#: file holds the SU2 mesh, for SU2Flow, and there is nothing to extrude.
FOAMMESH_SU2_NOTE = 'Holds the SU2 mesh the Gmsh run wrote, for SU2Flow.'


@dataclass(frozen=True)
class ExportEntry:
    """Registry row consumed by the GUI: truthful availability, never hidden."""
    entry_id: str
    label: str
    maturity: str            # 'stable' | 'experimental'
    available: bool
    reason: str              # why unavailable ('' when available)
    destination: str         # 'directory' | 'file' | 'in_case'
    suffix: str
    notes: str = ''
    #: Where the exported file would come from: ``'native'`` when a mesher
    #: already wrote it and the export is a copy, ``'derived'`` when this
    #: service builds it from the published case. Plan 30 WP-07 (F-08): the
    #: Gmsh run writes ``mesh.su2`` and the export page used to re-derive a
    #: different SU2 file through the VTK writer, so a user could be handed a
    #: mesh that was not the one their run produced.
    source: str = 'derived'
    source_path: str = ''

    def to_dict(self) -> dict:
        from foammesh.core.export import what_is_kept
        return {'entry_id': self.entry_id, 'label': self.label,
                'maturity': self.maturity, 'available': self.available,
                'reason': self.reason, 'destination': self.destination,
                'suffix': self.suffix, 'notes': self.notes,
                'source': self.source, 'source_path': self.source_path,
                # D09-S2. What the file keeps, said before it is written.
                'keeps': what_is_kept.of_entry(
                    self.entry_id, self.source, self.source_path)}


@dataclass(frozen=True)
class ExportOutcome:
    entry_id: str
    source: Path
    destination: Path
    total_bytes: int
    warnings: tuple[str, ...] = ()
    #: Plan 49 SR6 (DP-5914). What the result says beside the file: for
    #: SU2, that its markers are not coupling, and the configuration line a
    #: periodic pair needs.
    notes: tuple[str, ...] = ()
    #: Plan 49 SR6 (DP-5910). The hand-off sidecar written beside the file
    #: (:meth:`foammesh.core.import_export.handoff.HandoffResult.summary`).
    handoff: dict | None = None

    def to_dict(self) -> dict:
        result = {'entry_id': self.entry_id, 'source': str(self.source),
                  'destination': str(self.destination),
                  'total_bytes': self.total_bytes,
                  'warnings': list(self.warnings)}
        if self.notes:
            result['notes'] = list(self.notes)
        if self.handoff is not None:
            result['handoff'] = dict(self.handoff)
        return result


@dataclass(frozen=True)
class NativeExportResult:
    source: Path
    destination: Path
    warnings: tuple[str, ...]

    def to_dict(self) -> dict:
        return {'source': str(self.source),
                'destination': str(self.destination),
                'warnings': list(self.warnings)}


def _recorded_msh_identity(statistics) -> dict:
    """What the run's mesh read back as when the run wrote it.

    DP-7276. The runner reads back the ``.msh`` it wrote for FoamMesh. That
    is ``mesh.msh`` itself in a plain run, and the hidden copy beside it
    (row ``publisher_msh``) when the user's file has format options or a unit
    of its own: then the ``msh`` row carries no identity.
    """
    outputs = dict(dict(statistics or {}).get('outputs') or {})
    for row in ('msh', 'publisher_msh'):
        identity = dict((outputs.get(row) or {}).get('identity') or {})
        if identity:
            return identity
    return {}


def _conversion_input(artifact) -> tuple[Path, float]:
    """``(file to convert, coordinate scale)`` for the accepted run's mesh.

    DP-7276. The hidden copy is converted when the run wrote one: it is the
    file the recorded identity describes, and it always holds the names. The
    user's own file may not (MEASURED with Gmsh 4.15.2: MSH 1 keeps numbers
    only, and "save all" at MSH 2.2 drops every name). The copy is in metres,
    so a unit chosen for the mesh file is applied here, and the exported
    file is in the same unit as ``mesh.msh``.
    """
    from foammesh.core.gmsh.publish import publisher_source

    source = Path(artifact.get('path') or '')
    statistics = dict(
        (artifact.get('run_manifest') or {}).get('statistics') or {})
    recorded = dict(
        dict(statistics.get('outputs') or {}).get('publisher_msh') or {})
    copy = publisher_source(source)
    if (copy == source or not recorded
            or recorded.get('bytes') != copy.stat().st_size):
        return source, 1.0
    scaling = dict(statistics.get('unitScaling') or {})
    return copy, float(scaling.get('unitsPerMetre') or 1.0)


def _run_file_error(artifact) -> str:
    """Why the file :func:`_conversion_input` names is not the run's, or ``''``.

    DP-7355. Where the run wrote a copy in metres, ``mesh.msh`` is in the
    person's own format and unit, and the copy is the one that counts.
    """
    from foammesh.core.gmsh.publish import publisher_copy_path

    recorded = dict(dict(dict((artifact.get('run_manifest') or {}).get(
        'statistics') or {}).get('outputs') or {}).get('publisher_msh') or {})
    path = Path(artifact['path'])
    path = publisher_copy_path(path) if recorded else path
    if not path.is_file():
        return f'{path.name} is no longer there'
    if (recorded.get('bytes') != path.stat().st_size if recorded
            else file_digest(path) != artifact.get('sha256')):
        return f'{path.name} has changed since it was written'
    return ''


#: DP-7277. Said when an OpenFOAM section mesh is written as SU2.
_ONE_CELL_THICK_SU2 = (
    'this mesh is a two-dimensional case meshed for OpenFOAM, so the SU2 file '
    'is three-dimensional and one cell thick, with the two sides ({sides}) as '
    'markers. For a two-dimensional SU2 mesh, choose SU2 as the target solver '
    'and mesh again')


#: DP-7355. What the result of an SU2 file written from the run's mesh says.
_SU2_WHOLE_CELLS = (
    'The SU2 file holds the mesh as Gmsh run {run} made it, with {cells}. In '
    'the OpenFOAM mesh of the case some cells at its edges are merged into '
    'polyhedra, which SU2 cannot read.')
#: DP-7355. The way out where that mesh cannot be used.
_SU2_MESH_AGAIN = 'Choose SU2 as the target solver and mesh again.'


#: DP-7500. The same mesh in a file with no SU2 target to advise.
_ONE_CELL_THICK = (
    'this mesh is two-dimensional, so the file is one cell thick, with the '
    'two sides ({sides}) as surfaces')
#: DP-7500. The end of a refusal of a mesh changed after its run.
_CHANGED_WAY_OUT = (
    'Restore the mesh the run made, or mesh again, to write this format')


def su2_name_in(destination) -> str:
    """The name of the SU2 file inside the FoamMesh file *destination*."""
    # DP-8172. A long name is in the path of the files of the hand-off.
    return f'{_mesh_name_su2_reads(Path(destination).stem)[:80]}.su2'


def _mesh_name_su2_reads(stem: str) -> str:
    """DP-7388. *stem* as a file name SU2 and SU2Flow take: letters, digits
    and ``_ . + -``. A name that is one already is kept."""
    import re
    import unicodedata

    if re.fullmatch(r'[A-Za-z0-9_.+-]+', stem):
        return stem
    plain = unicodedata.normalize('NFKD', stem).encode('ascii', 'ignore')
    return re.sub(r'[^A-Za-z0-9_.+-]+', '_', plain.decode('ascii')).strip(
        '_.+- ') or 'mesh'


def _scale_points(dataset, factor: float) -> None:
    """Multiply the points of a grid read for one export by *factor*."""
    if factor == 1.0:
        return
    from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
    from vtkmodules.vtkCommonCore import vtkPoints

    points = vtkPoints()
    points.SetData(numpy_to_vtk(
        vtk_to_numpy(dataset.GetPoints().GetData()).astype('float64') * factor,
        deep=True))
    dataset.SetPoints(points)


def _one_cell_thick_warning(case: Path, text=_ONE_CELL_THICK_SU2
                            ) -> tuple[str, ...]:
    """The warning for the file of a 2D or wedge OpenFOAM mesh, if any."""
    from foammesh.core.import_export.handoff import read_boundary

    sides = [str(patch.get('name'))
             for patch in read_boundary(Path(case) / 'constant' / 'polyMesh')
             if patch.get('type') in ('empty', 'wedge')
             and patch.get('nFaces')]
    if not sides:
        return ()
    return (text.format(sides=names_text(sides)),)


def _classified(error: RuntimeError) -> ValueError:
    """Carry the converter's classification onto the refusal it becomes.

    EXPORT-01. :mod:`foammesh.core.export.gmsh_export` decides whether a
    conversion was interrupted, wrote something it could not read back, or
    never ran; the callers of this service raise on ValueError, so the word
    would be lost at the boundary unless it is carried across. Reading
    ``error.kind`` tells a caller which of the three it was without parsing
    the sentence.
    """
    refusal = ValueError(str(error))
    refusal.kind = getattr(error, 'kind', 'failed')
    return refusal


def _writer_rule(entry_id: str, mesh_file, error: ValueError) -> ValueError:
    """DP-7507. *error*, or the reason *entry_id* cannot hold this mesh.

    The writer panel of the Export page refuses such a mesh by the measured
    table of formats before it writes, this form by reading the file back.
    Where the file did not come back whole and the table says why, the form
    says the same.
    """
    from foammesh.core.gmsh import export_writers as writers
    from foammesh.core.mesh.census import element_census

    try:
        census = element_census(mesh_file)
        families = [name for counts in (census.volume_by_family,
                                        census.surface_by_family)
                    for name, count in counts.items() if count]
        reason = writers.refusal(entry_id, writers.MeshFacts(
            nodes=census.point_count, order=census.element_order,
            dimension=census.dimension, families=tuple(
                writers.QUAD if name == 'quadrilateral' else name
                for name in families)))
    except Exception:                                        # noqa: BLE001
        return error
    if not reason:
        return error
    if writers.CONVERSIONS['first_order_copy'][0] in reason:
        reason += ' That choice is under Write mesh on the Export page.'
    refusal = ValueError(reason)
    refusal.kind = getattr(error, 'kind', _gmsh.MALFORMED)
    return refusal


def _su2_handoff(target: Path, **about) -> dict:
    """Write the hand-off beside the new ``.su2`` at *target*.

    DP-8110. When it cannot be written (an older one is open in another
    program) the mesh goes too: a failed export leaves nothing.
    """
    from foammesh.core.import_export.handoff import write_su2_handoff
    try:
        return write_su2_handoff(target, **about).summary()
    except OSError:
        target.unlink(missing_ok=True)
        raise


def path_bytes(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    if path.is_dir():
        return sum(item.stat().st_size for item in path.rglob('*') if item.is_file())
    return 0


def mesh_content_mark(case_path) -> str:
    """DP-9410. What the case's mesh is: the size of every ``polyMesh`` file
    and the patches, which a reopened case keeps. '' when there is none."""
    case = Path(case_path)
    folders = [case / 'constant' / 'polyMesh']
    folders += sorted((case / 'constant').glob('*/polyMesh'))
    mark = hashlib.sha1()
    found = False
    for folder in folders:
        try:
            for entry in sorted(folder.iterdir()):
                if not entry.is_file():
                    continue
                found = True
                mark.update(f'{entry.relative_to(case).as_posix()} '
                            f'{entry.stat().st_size};'.encode())
                if entry.name.startswith('boundary'):
                    mark.update(entry.read_bytes())
        except OSError:
            continue
    return mark.hexdigest() if found else ''


def record_export_event(case_path, *, entry_id: str, destination, total_bytes: int,
                        warnings=(), status: str = 'applied', details: dict | None = None):
    """Shared export-history hook for Case Tools export and the authored step."""
    payload = {'destination': str(destination), 'total_bytes': int(total_bytes),
               'warnings': [str(item) for item in warnings],
               'mesh_mark': mesh_content_mark(case_path)}   # DP-9410
    payload.update(details or {})
    # DP-9369. A copy of the case takes its history along, and showed the
    # export of the older version as its own.
    from foammesh.core.case.project_files import case_name
    payload.setdefault('case', case_name(case_path))
    return record_artifact_event(
        case_path, operation=f'export:{entry_id}', status=status, details=payload)


def _dataset_count(dataset, method: str) -> int:
    """A census read off the dataset that was actually written.

    The VTK reader hands back a dataset, not a document, so the only honest
    count an export can file is the one the object it wrote reports. A build
    whose reader answers neither call files no number rather than a zero that
    would read as an empty mesh.
    """
    call = getattr(dataset, method, None)
    if call is None:
        return 0
    try:
        return int(call())
    except Exception:
        return 0


def _kept_run_id(case_path) -> str:
    """The newest run this case kept, or ``''`` when it kept none.

    ``accepted_run_layout`` answers the same question but returns ``None`` for
    a kept run that recorded no processor layout, which is exactly the case a
    serial mesh leaves behind. The run id is still a fact then, and it is the
    one thing that lets a reader trace an export back to the mesh it came
    from, so it is read on its own here.
    """
    from foammesh.core.gmsh.manifest import (
        EXPORTABLE, run_disposition, run_documents)

    for root, document in run_documents(case_path):
        if run_disposition(document) in EXPORTABLE:
            return str(document.get('run_id') or root.name)
    return ''


def _split_boundary(names, surface_roles: dict) -> tuple[list, int]:
    """``(boundary names, nodes added)`` after the run split its surfaces.

    DP-7268. A run made before the fix recorded its boundary names and its
    node count before it split a baffle, a fan or a porous sheet into two
    sides. What it split is in the same record, so the finished mesh can be
    described from it. A record that already holds the sides is left alone.
    """
    names = list(names)
    added = 0
    for jump in surface_roles.get('jumps') or ():
        if jump.get('name') in names:
            names.remove(jump['name'])
            names.extend(str(side) for side in jump.get('sides') or ())
            added += int(jump.get('duplicatedNodes') or 0)
    for baffle in surface_roles.get('baffles') or ():
        if baffle.get('name') in names and baffle.get('slave') \
                and baffle['slave'] not in names:
            names.append(str(baffle['slave']))
            added += int(baffle.get('duplicatedNodes') or 0)
    return names, added


def _su2_identity_problems(census, document: dict) -> tuple[list, list]:
    """Hold an SU2 file against the identity the run recorded for it.

    Plan 31 CP-05 item 5. The export used to be accepted on "it has volume
    elements", which a truncated or half-copied file also has. What identifies
    a mesh to the solver that reads it is its boundary: the markers, their
    names, and how many cells they bound.

    MEASURED against archived Gmsh reproductions at first and second order:
    ``NELEM`` equals ``statistics.mesh.cells``, ``NPOIN`` equals
    ``statistics.mesh.nodes``, and the number of ``MARKER_TAG`` blocks equals
    ``statistics.groups.boundarySurfaces`` in every one. Counts that must
    match are refusals; the point count is reported as a warning instead,
    because a mismatch there is a reason to look rather than a reason to
    withhold a mesh the user asked for.

    An older run that recorded no statistics is not a fault: there is simply
    nothing to check it against, and it is exported as before.
    """
    statistics = dict(document.get('statistics') or {})
    mesh = dict(statistics.get('mesh') or {})
    groups = dict(statistics.get('groups') or {})
    problems: list = []
    warnings: list = []

    markers = list(census.markers)
    if not markers:
        problems.append('the copied file names no boundary markers, so the '
                        'mesh has no boundary identity to give the solver')
    blank = [name for name in markers if not str(name).strip()]
    if blank:
        problems.append('the copied file has an unnamed boundary marker')
    duplicated = sorted({name for name in markers if markers.count(name) > 1})
    if duplicated:
        problems.append('the copied file names the boundary '
                        + names_text(duplicated) + ' more than once')

    # DP-63. The names the run grouped its boundary into, which is what a
    # marker is. This used to read `boundarySurfaces`, the count of surface
    # *entities*, and a named STL surface is deliberately one patch however
    # many faces it became -- so a pipe from one solid meshed as six surfaces
    # under one name, and every SU2 export of it was refused for carrying one
    # marker instead of six. MEASURED on `test_cases/gmsh/pipe_stl_su2`.
    expected_names = [str(name) for name in (groups.get('boundaryGroupNames') or ())
                      if str(name).strip()]
    expected_names, split_nodes = _split_boundary(
        expected_names, dict(statistics.get('surfaceRoles') or {}))
    if expected_names and markers:
        missing = sorted(set(expected_names) - set(str(name) for name in markers))
        extra = sorted(set(str(name) for name in markers) - set(expected_names))
        if missing:
            problems.append(
                'the run named the boundary ' + names_text(missing)
                + ' and the copied file does not carry '
                + ('them' if len(missing) > 1 else 'it'))
        if extra:
            problems.append(
                'the copied file names the boundary ' + names_text(extra)
                + ' and the run recorded no such patch')
    else:
        # A manifest from before the names were recorded. A group is one or
        # more surfaces and never none, so more markers than surfaces is
        # impossible and fewer is ordinary; that inequality is the part of
        # the old equality check that was ever true.
        expected_markers = groups.get('boundarySurfaces')
        if (isinstance(expected_markers, int) and expected_markers > 0
                and markers and len(markers) > expected_markers):
            problems.append(
                f'the run meshed {expected_markers} boundary surfaces but the '
                f'copied file carries {len(markers)} markers '
                f'({names_text(str(name) for name in markers)}), which is more '
                f'boundary than the run had to give it')

    expected_cells = mesh.get('cells')
    if isinstance(expected_cells, int) and expected_cells > 0:
        if census.volume_count != expected_cells:
            problems.append(
                f'the run wrote {expected_cells} cells but the copied file '
                f'holds {census.volume_count}')

    # DP-7491. A layer leaves CAD points behind that no surface uses (two on
    # a pipe). Gmsh counts the node on each and writes neither, so a file is
    # whole with the nodes the run's own mesh file read back with.
    counts = [count + split_nodes for count in (
        _recorded_msh_identity(statistics).get('nodes'), mesh.get('nodes'))
        if isinstance(count, int) and count > 0]
    if counts and census.point_count not in counts:
        warnings.append(
            f'the run recorded {counts[0]} nodes and the exported '
            f'file holds {census.point_count}')
    return problems, warnings


#: DP-9491. Of a tool that is still being looked for, as the menus say it.
CHECKING_OPENFOAM = 'Checking the OpenFOAM environment…'


class ImportExportService:
    """Single service boundary for menu and authored-workflow export callers."""

    def __init__(self, utilities: dict[str, str] | None = None, *,
                 staging_id: str = '',
                 reasons: dict[str, str] | None = None):
        """*reasons*: why a utility is not among *utilities*, where that is
        not that it was looked for and not found (DP-9491)."""
        self._utilities = dict(utilities or {})
        self._reasons = dict(reasons or {})
        self._staging_id = staging_id

    def formats(self, *, case_path=None):
        """Every format, with a readiness report for this case's mesh.

        Plan 28: without ``case_path`` this can only say whether a writer
        exists, and that is what it used to say -- so SU2 read as ready for
        every snappyHexMesh case, whose polyhedra SU2 cannot open. Pass the
        case and the mesh's own census decides.
        """
        census = self._census(case_path)
        return [(fmt, readiness(fmt, census=census)) for fmt in list_formats()]

    @staticmethod
    def _census(case_path):
        """The mesh census, or None when there is nothing to census yet.

        An unreadable or absent mesh is not an error here: the export page is
        shown before a mesh exists, and it must list the formats.
        """
        if case_path is None:
            return None
        from foammesh.core.mesh.census import cell_census
        census = cell_census(case_path)
        return None if census.read_error else census

    def format_summary(self, *, case_path=None) -> tuple[dict, ...]:
        return tuple({
            'format': fmt.value, 'available': report.ok, 'warnings': tuple(report.warnings),
            'errors': tuple(report.errors),
        } for fmt, report in self.formats(case_path=case_path))

    @staticmethod
    def native_su2_artifact(case_path):
        """The ``mesh.su2`` the *accepted* Gmsh run wrote, or ``None``.

        Plan 30 WP-07 (F-08). Gmsh's own SU2 writer is the one SU2 writer: it
        is what the run produced, it is what the manifest records, and it is
        what a second-order mesh only exists as. This is how the export side
        finds it instead of writing a second file of its own.

        Plan 31 CP-05 item 5. It used to ask for the *latest* such file.
        MEASURED with an accepted run A followed by a candidate B that the
        quality gate refused: the export handed the user B's mesh, under A's
        name, with B's boundary markers in it. The question an exporter has to
        ask is which artifact was accepted, and that is what
        :func:`accepted_artifact` answers.

        Plan 49 SR6 (DP-5765, DP-5912). :func:`accepted_artifact` walks
        every kept run, newest first, to the first that wrote the format, so
        when the newest kept run wrote no ``mesh.su2`` (a Gmsh run aimed at
        OpenFOAM) it answered with a file an *older* run wrote: not the mesh
        the case now holds. Only the newest kept run's own file is the mesh.
        """
        if case_path is None:
            return None
        try:
            from foammesh.core.gmsh.manifest import (
                accepted_artifact, accepted_run_engine)
            artifact = accepted_artifact(Path(case_path), 'su2')
            if artifact is None:
                return None
            newest = accepted_run_engine(Path(case_path))
            if newest is None or \
                    str(artifact.get('run_id')) != newest['run_id']:
                return None
            if mesh_changed_after(case_path, artifact.get('run_manifest')):
                # DP-7500. The case was scaled, moved, repaired, restored or
                # imported over since; this file is the mesh before that.
                return None
            return artifact
        except Exception:                                    # noqa: BLE001
            return None

    @classmethod
    def su2_model_refusal(cls, case_path) -> str:
        """Why what was meshed has no form in an SU2 file, such as a solid
        body beside the fluid, or ``''``. DP-9529: the list of the formats
        asks the same as the export, before it is pressed."""
        from foammesh.core.gmsh.manifest import accepted_run_engine
        from foammesh.core.import_export.handoff import (
            su2_intent_refusal, su2_mesh_refusal, su2_missing_boundaries)

        case = Path(case_path)
        run = accepted_run_engine(case)
        own = cls.native_su2_artifact(case) is not None
        # DP-7272. The recorded interfaces are the polyMesh's. The run's own
        # mesh.su2 is another mesh, and its job says what it was made with.
        return (su2_intent_refusal(None if own else case, run)
                or su2_mesh_refusal(run, own)
                or su2_missing_boundaries(case)[0])

    @classmethod
    def su2_route_refusal(cls, case_path) -> str:
        """Why this case's mesh cannot be exported as SU2, or ``''``.

        DP-5753. Plan 28 makes SU2 a Gmsh-route output only, and nothing held
        the export to it: MEASURED 2026-10-24, a case holding nothing but a
        published hexahedral polyMesh -- no Gmsh run at all -- was offered SU2
        and :meth:`export_su2` wrote it through the polyMesh writer, the route
        its docstring called "the only route a snappyHexMesh case has".

        The mesh is the Gmsh route's when the newest kept run is a Gmsh run.
        When that run left no ``mesh.su2`` (one aimed at OpenFOAM), the SU2
        file is still derived from the published polyMesh, so the polyMesh has
        to be that route's too: a case sidecar that says snappyHexMesh or an
        import wrote it is refused, whatever the manifests say.
        """
        if case_path is None:
            return _su2_refusal('there is no case to export')
        from foammesh.core.gmsh.manifest import accepted_run_engine

        case = Path(case_path)
        kept = accepted_run_engine(case)
        if kept is None:
            return _su2_refusal(
                'this case has no kept Gmsh run, so neither a mesh.su2 nor '
                'a constant/polyMesh here came from Gmsh')
        engine = kept['engine_id']
        if engine != 'gmsh':
            name = _route_name(engine) or engine
            return _su2_refusal(
                f'this case\'s mesh comes from a {name} run '
                f'({kept["run_id"]})')
        if cls.native_su2_artifact(case) is not None:
            return ''
        producer = _poly_mesh_producer(case)
        if producer == 'external':
            return _su2_refusal(
                'the mesh in constant/polyMesh was imported, not meshed by '
                'Gmsh')
        if _route_engine(producer) not in ('', 'gmsh'):
            return _su2_refusal(
                f'the mesh in constant/polyMesh was written by '
                f'{_route_name(producer)}, not by Gmsh run {kept["run_id"]}')
        return ''

    @staticmethod
    def native_msh_artifact(case_path):
        """The ``mesh.msh`` the *accepted* Gmsh run wrote, or ``None``.

        The same question :meth:`native_su2_artifact` asks, about the file the
        conversion formats are written from. Every run writes this one -- it is
        what the polyMesh publisher, the element census and the fidelity check
        all read -- so it is there whenever an accepted Gmsh run is.
        """
        if case_path is None:
            return None
        try:
            from foammesh.core.gmsh.manifest import accepted_artifact
            return accepted_artifact(Path(case_path), 'msh')
        except Exception:                                    # noqa: BLE001
            return None

    @classmethod
    def su2_run_mesh(cls, case_path) -> tuple[dict | None, str]:
        """``(the run's mesh, reason)`` for a case SU2 cannot read.

        DP-7355. The mesh Gmsh made has no polyhedra: publishing it for
        OpenFOAM merges cells at its edges. The SU2 file is written from the
        run's ``mesh.msh`` while the case still holds the mesh it was
        published as, asked as the other Gmsh formats ask it. ``(None, '')``
        when the mesh in the case can be read by SU2 as it is, or there is
        none; otherwise the reason is the whole refusal.
        """
        census = cls._census(case_path)
        if census is None or not census.reason:
            return None, ''
        from foammesh.core.gmsh.manifest import accepted_run_engine
        run_id = (accepted_run_engine(case_path) or {}).get('run_id', '')
        artifact = cls.native_msh_artifact(case_path)
        document = (artifact or {}).get('run_manifest') or {}
        advice = _SU2_MESH_AGAIN
        if (artifact is None or artifact.get('run_id') != run_id
                or not dict(dict(document.get('publication') or {}).get(
                    'export') or {}).get('checksums')):
            # The reader answers with an older run's file where this has none.
            reason = (f'Gmsh run {run_id} made this mesh, and its file with '
                      'the cells as they were is no longer there')
        elif mesh_changed_after(case_path, document):
            reason = (f'Gmsh run {run_id} made a mesh without them, and '
                      f'{changed_note(run_id)}')
            advice = ('Restore the mesh the run made, or choose SU2 as the '
                      'target solver and mesh again.')
        else:
            reason = _run_file_error(artifact)
            if not reason:
                return artifact, ''
            reason = (f'Gmsh run {run_id} made a mesh without them, but '
                      f'its file cannot be used: {reason}')
        return None, f'{census.reason}. {reason}. {advice}'

    def gmsh_conversion_source(self, case_path):
        """``(artifact, reason)`` for the Gmsh conversion route on this case.

        The artifact is ``None`` and the reason says which of the three things
        is missing: a Gmsh writer, an accepted run, or a run whose ``.msh`` is
        still the file it recorded.
        """
        if not _gmsh.is_available():
            return None, ('Gmsh export needs the gmsh module on the host '
                          '(pip install "foammesh[export]") or the qualified '
                          'WSL Gmsh runtime')
        artifact = self.native_msh_artifact(case_path)
        if artifact is None:
            return None, NO_ACCEPTED_RUN
        if mesh_changed_after(case_path, artifact.get('run_manifest')):
            # DP-7500. The run's file is not the mesh of the case any more.
            return None, changed_note(artifact.get('run_id', ''))
        from foammesh.core.gmsh.manifest import artifact_provenance_error
        problem = artifact_provenance_error(artifact)
        if problem:
            return None, problem
        return artifact, ''

    def _conversion_entry(self, entry_id, case_path, source, reason) -> ExportEntry:
        """One export row for a format the Gmsh writer converts into."""
        spec = format_spec(GMSH_CONVERSION_FORMATS[entry_id][0])
        note = spec.notes
        if source is not None:
            note = (f'Converted from mesh.msh written by Gmsh run '
                    f'{source.get("run_id", "")}. {note}').strip()
        return ExportEntry(
            entry_id=entry_id, label=spec.display_name,
            maturity=spec.maturity.value, available=source is not None,
            reason=reason, destination='file',
            suffix=spec.extensions[0] if spec.extensions else '',
            notes=note, source='native' if source is not None else 'derived',
            source_path=str((source or {}).get('path', '')))

    def export_entries(self, *, case_path=None,
                       target_solver: str = '') -> tuple[ExportEntry, ...]:
        """Every export format, visible with a truthful availability reason.

        *target_solver* is the solver the case is meshed for, when the caller
        knows it: the FoamMesh file holds an OpenFOAM mesh only, for now.
        """
        entries = []
        native_su2 = self.native_su2_artifact(case_path)
        # DP-5753. Asked only for a case: without one the list says which
        # writers exist, as it always has.
        su2_refusal = (self.su2_route_refusal(case_path)
                       if case_path is not None else '')
        conversion_source, conversion_reason = self.gmsh_conversion_source(case_path)
        changed = changed_run(case_path) if case_path is not None else None
        reports = self.formats(case_path=case_path)
        for fmt, report in reports:
            spec = capability(fmt)
            entry = ExportEntry(
                entry_id=fmt.value, label=spec.display_name or fmt.value,
                maturity=spec.maturity, available=report.ok,
                reason='; '.join(report.errors),
                destination='directory' if fmt is ExportFormat.OPENFOAM else 'file',
                suffix=spec.suffix, notes=spec.notes)
            if fmt is ExportFormat.OPENFOAM:
                # Listed first (FOAMCAD_HANDOFF_2 R16). It packs the same
                # OpenFOAM mesh, so it is available exactly when that is.
                entries.append(self._foammesh_entry(report, target_solver))
            if fmt is ExportFormat.SU2 and native_su2 is not None:
                # The file exists. Whatever the polyMesh census says -- and on
                # a second-order run there is no polyMesh to census -- the
                # export is a copy of a mesh that is already on disk.
                #
                # Unless it is no longer that mesh: a run directory is an
                # ordinary folder in the user's case, and the page says so
                # here rather than letting the export discover it (CP-05
                # item 5).
                from foammesh.core.gmsh.manifest import artifact_provenance_error
                problem = artifact_provenance_error(native_su2)
                entry = replace(
                    entry, available=not problem, reason=problem,
                    source='native',
                    source_path=str(native_su2.get('path', '')),
                    notes=(f'Copies mesh.su2 written by Gmsh run '
                           f'{native_su2.get("run_id", "")}.').strip())
            if (fmt is ExportFormat.SU2 and native_su2 is None
                    and not su2_refusal and case_path is not None):
                # DP-7355. The run's own mesh, where SU2 cannot read the
                # merged cells of the one in the case.
                run_mesh, reason = self.su2_run_mesh(case_path)
                if run_mesh is not None:
                    entry = replace(
                        entry, available=True, reason='',
                        source_path=str(run_mesh.get('path', '')),
                        notes=(f'Written from the mesh Gmsh run '
                               f'{run_mesh.get("run_id", "")} made, before '
                               'cells at its edges were merged for '
                               'OpenFOAM.'))
                elif reason:
                    entry = replace(entry, available=False, reason=reason)
            if fmt is ExportFormat.SU2 and su2_refusal:
                # DP-5753. Listed and disabled with the reason, not hidden: a
                # snappyHexMesh project still sees SU2 and why it is not on
                # offer (see ``ExportForm._fillFormats``).
                entry = replace(entry, available=False, reason='; '.join(
                    item for item in (su2_refusal, entry.reason) if item))
            if fmt is ExportFormat.CGNS and conversion_source is not None:
                # Plan 31 FC-F. One CGNS row, two routes, the working one
                # preferred -- rather than a second row that says CGNS again.
                # MEASURED on this host: `vtkmodules.vtkIOCGNSWriter` is not
                # installed, so the VTK route's readiness is an error and this
                # row was permanently `(not available)` in the dialog. The
                # Gmsh writer needs no VTK CGNS module, and FC-A measured that
                # it keeps every group name.
                entry = replace(
                    entry, available=True, reason='', source='native',
                    source_path=str(conversion_source.get('path', '')),
                    notes=self._conversion_entry(
                        'cgns', case_path, conversion_source, '').notes)
            if changed is not None and fmt in (
                    ExportFormat.GMSH, ExportFormat.CGNS):
                entry = self._changed_entry(entry, reports, changed)
            entries.append(entry)
        if str(target_solver or '') == 'su2':
            # R16. A case meshed for SU2 packs its SU2 mesh: the entry is
            # offered exactly when the SU2 export is, with its reason.
            su2 = next((item for item in entries
                        if item.entry_id == ExportFormat.SU2.value), None)
            entries = [replace(item, available=bool(su2 and su2.available),
                               reason=(su2.reason if su2 else
                                       'SU2 is not an export of this build'),
                               notes=FOAMMESH_SU2_NOTE,
                               source=su2.source if su2 else 'derived',
                               source_path=su2.source_path if su2 else '')
                       if item.entry_id == 'foammesh' else item
                       for item in entries]
        for entry_id in ('med', 'unv'):
            entry = self._conversion_entry(
                entry_id, case_path, conversion_source, conversion_reason)
            entries.append(entry if changed is None else
                           self._changed_entry(entry, reports, changed))
        entries.append(self._utility_entry(
            'openfoam_format', 'OpenFOAM ASCII/binary conversion (in place)',
            FORMAT_CONVERT_UTILITY, destination='in_case', maturity='stable',
            notes='Rewrites case IO objects via foamFormatConvert using controlDict write settings.'))
        entries.append(self._utility_entry(
            'fluent', 'Fluent mesh (.msh) via foamMeshToFluent',
            FLUENT_EXPORT_UTILITY, destination='file', maturity='stable',
            notes='Documented Fluent limitations apply.'))
        return tuple(entries)

    @staticmethod
    def _changed_entry(entry, reports, run) -> ExportEntry:
        """DP-7500. *entry* when it is written from the mesh in the case,
        which is no longer the one *run* made: offered exactly when that mesh
        can be written as ``.msh``, which it is converted from."""
        report = next(item for fmt, item in reports
                      if fmt is ExportFormat.GMSH)
        reason = '; '.join(report.errors)
        note = changed_note(run.get('run_id', ''))
        return replace(
            entry, available=not reason, source='derived', source_path='',
            reason=f'{reason} {_CHANGED_WAY_OUT}.' if reason else '',
            notes=f'Written from the mesh in the case: {note}.')

    @staticmethod
    def _foammesh_entry(report, target_solver: str) -> ExportEntry:
        """The encrypted single-file export for the solver applications."""
        spec = format_spec('mesh.foammesh.export')
        reason = '; '.join(report.errors)
        # A case meshed for SU2 packs its SU2 mesh; ``export_entries`` sets
        # that entry from the SU2 one once it is known.
        return ExportEntry(
            entry_id='foammesh', label=spec.display_name,
            maturity=spec.maturity.value, available=not reason, reason=reason,
            destination='in_case', suffix=spec.extensions[0],
            notes=spec.notes)

    def _utility_entry(self, entry_id, label, utility_name, *, destination, maturity,
                       notes) -> ExportEntry:
        registry_spec = format_spec(f'mesh.{entry_id}.export')
        available = bool(self._utilities.get(utility_name))
        return ExportEntry(
            entry_id=entry_id, label=registry_spec.display_name or label,
            maturity=registry_spec.maturity.value or maturity, available=available,
            reason='' if available else self._reasons.get(utility_name) or
            f'{utility_name} was not found in the configured OpenFOAM environment',
            destination=destination,
            suffix=registry_spec.extensions[0] if registry_spec.extensions else '',
            notes=registry_spec.notes or notes)

    def export_native_case(self, source: str | Path, destination: str | Path,
                           *, check=lambda: None, committing=lambda: None,
                           ) -> NativeExportResult:
        """Copy the case to *destination*. *check* is asked before each file
        and *committing* before the copy gets its name; either may raise
        (a Cancel), and then nothing is left (DP-8821)."""
        source_path = Path(source).resolve()
        destination_path = Path(destination).resolve()
        if source_path == destination_path or destination_path.is_relative_to(source_path):
            raise ValueError('export destination must not be the source or a child of it')
        from foammesh.core.import_export.overwrite import is_free
        if not is_free(destination_path):                       # DP-8755
            raise FileExistsError(f'export destination already exists: {destination_path}')
        # A mesh that was written halfway -- a run killed between `owner` and
        # `neighbour`, a copy that ran out of disk -- used to export without a
        # word, and the reader met it as an unreadable case in whatever solver
        # they took it to.  DP-266 named it here, in one of the two callers;
        # the verdict itself now names it, so this route and the native writer
        # and everything else that reads an ``ExportReport`` refuse on the one
        # sentence.  The explicit check that stood here is gone rather than
        # left unreachable behind ``validate_case``.
        report = validate_case(source_path)
        if not report.ok:
            raise ValueError('; '.join(report.errors))
        # Plan 50 IP15 (DP-6424). This route copies the case byte for byte
        # and has no OpenFOAM runtime to convert with; a binary working case
        # copied here would leave the exported mesh binary, which no export
        # has ever written. Refused with the route that converts it.
        from foammesh.openfoam.working_format import binary_meshes
        if binary_meshes(source_path / 'constant'):
            raise ValueError(
                'the mesh is written in binary and this export copies the '
                'case as it is; use the OpenFOAM case export '
                '(case.export.authored), which converts it to ASCII')
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        staging = long_paths.beside(
            destination_path, 'export', deepest=max(
                long_paths.deepest_in(source_path / name) + 1 + len(name)
                for name in ('0', 'constant', 'system')))

        def copied(one, other):
            check()
            return shutil.copy2(one, other)
        try:
            staging.mkdir()
            for name in ('0', 'constant', 'system'):
                source_item = source_path / name
                if source_item.is_dir():
                    shutil.copytree(source_item, staging / name, copy_function=copied)
            foam_marker = source_path / 'case.foam'
            if foam_marker.is_file():
                shutil.copy2(foam_marker, staging / foam_marker.name)
            from foammesh.core.import_export.foammesh_records import engine_of
            if engine_of(None, source_path) == 'snappy':        # DP-8965
                from foammesh.core.mesh import empty_zones
                empty_zones.leave_out([staging / 'constant' / 'polyMesh'])
            committing()
            if destination_path.is_dir():
                destination_path.rmdir()                        # it is empty
            replace_retrying(staging, destination_path)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        record_export_event(
            source_path, entry_id=ExportFormat.OPENFOAM.value,
            destination=destination_path, total_bytes=path_bytes(destination_path),
            warnings=report.warnings)
        return NativeExportResult(source_path, destination_path, tuple(report.warnings))

    def export_vtu(self, case_path: str | Path, destination: str | Path) -> ExportOutcome:
        case = Path(case_path).resolve()
        target = self._prepare_file_destination(destination, '.vtu')
        dataset, source = self._native_msh_dataset(case)
        scale = 1.0
        if dataset is None:
            dataset = load_case_dataset(case)
            scale = self._file_units_per_metre(case)
            _scale_points(dataset, scale)
        expected = (dataset.GetNumberOfPoints(), dataset.GetNumberOfCells())
        with self._staged(target) as staging:
            write_vtu(dataset, staging)
            actual = read_vtu_counts(staging)
            if actual != expected:
                raise ValueError(
                    f'VTU validation failed: wrote {expected} points/cells '
                    f'but read back {actual}')
            # DP-7485. The counts are the dataset's own; the mesh is the case's.
            problems = (native_vtu_problems(staging, source) if source
                        else vtu_problems(staging, case, scale=scale))
            if problems:
                raise ValueError(
                    'VTU validation failed: ' + '; '.join(problems))
        outcome = ExportOutcome(ExportFormat.VTK.value, case, target, path_bytes(target))
        details = {'points': actual[0], 'cells': actual[1]}
        if source:
            details['source'] = source
        record_export_event(case, entry_id=outcome.entry_id, destination=target,
                            total_bytes=outcome.total_bytes, details=details)
        return outcome

    @classmethod
    def _file_units_per_metre(cls, case: Path) -> float:
        """How many of the chosen file units one metre of the polyMesh is.

        DP-7363. The Export page says the files written for the user are in
        the chosen unit, and only the OpenFOAM and SU2 files stay in metres.
        The unit is the Gmsh run's, so a mesh of another route keeps its own.
        """
        if cls.su2_route_refusal(case):
            return 1.0
        document = (cls.native_msh_artifact(case) or {}).get('run_manifest')
        scaling = dict(dict((document or {}).get('statistics') or {}).get(
            'unitScaling') or {})
        return float(scaling.get('unitsPerMetre') or 1.0)

    def _native_msh_dataset(self, case: Path):
        """``(grid of cells, path)`` read from the accepted run's ``mesh.msh``
        when the case has no published polyMesh, else ``(None, '')``.

        DP-6473. MEASURED (walk ``g-su2``): an SU2-target Gmsh run publishes
        no polyMesh (Plan 28), and the VTU export, which read only the
        polyMesh, was refused. The run's own mesh is written instead. A case
        with a polyMesh (every OpenFOAM target) is read as before.

        DP-7361. The cells of a two-dimensional run are its faces. Only the
        run's own record says so: a 3D mesh without volume cells is refused.
        """
        mesh = case / 'constant' / 'polyMesh'
        if any((mesh / name).exists() for name in
               ('points', 'faces', 'points.gz', 'faces.gz')):  # DP-7426
            return None, ''
        artifact = self.native_msh_artifact(case)
        if artifact is None:
            return None, ''
        from foammesh.core.gmsh.manifest import artifact_provenance_error
        problem = artifact_provenance_error(artifact)
        if problem:
            raise ValueError(problem)
        from foammesh.core.mesh.msh_scene import read_msh_scene, section_grid
        path = str(artifact.get('path') or '')
        mesh = dict(dict((artifact.get('run_manifest') or {}).get(
            'statistics') or {}).get('mesh') or {})
        if mesh.get('dimension') == 2:
            return section_grid(path), path
        scene = read_msh_scene(path, file_unit=True)
        grid = scene.vtk_mesh['']['internalMesh']
        return grid, path

    @staticmethod
    def _identity_problems(census, *, nodes=None, cells=None, names=(),
                           wrote='the mesh holds',
                           recorded='no group names were recorded for this mesh'
                           ) -> tuple[list, list]:
        """Hold a converted file against the identity it is supposed to have.

        Plan 31 DP-23 split this out of :meth:`_conversion_identity_problems`.
        Two routes now convert a mesh and have to prove the result: the MED,
        UNV and CGNS exports, whose expectation is what the accepted Gmsh run
        recorded, and the Gmsh export, whose expectation is the interchange it
        just wrote from the published polyMesh. The comparison is the same
        one; only where the expectation comes from differs.
        """
        problems: list = []
        warnings: list = []
        expected_names = [str(name).strip() for name in names if str(name).strip()]

        for expected, key, label in ((nodes, 'nodes', 'nodes'),
                                     (cells, 'cells', 'cells')):
            if isinstance(expected, int) and expected > 0 and census.get(key) != expected:
                problems.append(
                    f'{wrote} {expected} {label} and the converted file '
                    f'holds {census.get(key)}')

        if expected_names:
            found = set(census.get('groups') or ())
            lost = sorted(name for name in expected_names if name not in found)
            if lost:
                problems.append(
                    'these names did not survive the conversion: '
                    + names_text(lost))
        elif census.get('groups'):
            warnings.append(
                f'{recorded}, so the '
                f'{len(census["groups"])} names in the exported file could '
                'not be held against it')
        else:
            problems.append(
                'the converted file carries no physical group names, so it '
                'has no boundary identity to give the solver that reads it')
        return problems, warnings

    def _conversion_identity_problems(self, census, artifact) -> tuple[list, list]:
        """Hold a converted file against the identity the run recorded.

        The same question :func:`_su2_identity_problems` asks of the SU2 copy,
        put to a file this application converted rather than copied. The run
        recorded what it meshed -- ``statistics.mesh`` -- and what its own
        ``.msh`` read back as, group names included, in
        the identity in ``statistics.outputs``
        (:func:`_recorded_msh_identity`). A conversion that dropped a patch
        name is refused here rather than handed over as a mesh whose
        boundaries the receiving solver cannot tell apart.

        A run that recorded nothing to compare against is not a fault: there
        is simply nothing to check, and that is reported as a warning.
        """
        statistics = dict((artifact.get('run_manifest') or {}).get('statistics') or {})
        mesh = dict(statistics.get('mesh') or {})
        identity = _recorded_msh_identity(statistics)
        expected_names = [
            str(name).strip()
            for name in (dict(identity.get('expected') or {}).get('groups')
                         or identity.get('groups') or ())
            if str(name).strip()]
        # DP-2733. A conversion reads the run's ``.msh``, and the counts it is
        # held to are the ones that file read back as. ``statistics.mesh`` is
        # the model in the mesher's memory, which counts nodes no element of
        # a named group uses (32,240 against the file's 32,238 on the elbow),
        # so every MED, UNV and CGNS export of it was refused.
        nodes = identity.get('nodes') or mesh.get('nodes')
        cells = identity.get('cells') or mesh.get('cells')
        problems, warnings = self._identity_problems(
            census, nodes=nodes, cells=cells,
            names=expected_names, wrote='the run wrote',
            recorded='the run recorded no group names for its mesh')
        if not cells and not census.get('cells'):
            # DP-7275. Nothing was recorded to compare with, and there is
            # still no mesh to hand over.
            problems.append('the converted file holds no cells')
        return problems, warnings

    def _export_by_gmsh_conversion(self, case_path, destination, *,
                                   entry_id: str) -> ExportOutcome:
        """Convert the accepted run's ``mesh.msh`` and prove what came out.

        Plan 31 FC-F. The writer is FC-A's; what is added here is the two
        things an export owes the person receiving the file -- that its source
        is the mesh the user accepted (hash and size, not existence), and that
        the file which landed on disk still carries the counts and the patch
        names that mesh had. Both are checked on the artifact, never on the
        call having returned without raising.
        """
        registry_id, suffix = GMSH_CONVERSION_FORMATS[entry_id]
        case = Path(case_path).resolve()
        run = changed_run(case)
        if run is not None:
            return self._export_changed_mesh(
                case, self._prepare_file_destination(destination, suffix), run,
                entry_id=entry_id, registry_id=registry_id)
        artifact, reason = self.gmsh_conversion_source(case)
        if artifact is None:
            raise ValueError(f'{entry_id} export is not available: {reason}')
        source = Path(artifact.get('path') or '')
        converted, scale = _conversion_input(artifact)
        mesh = dict(dict((artifact.get('run_manifest') or {}).get('statistics')
                         or {}).get('mesh') or {})
        options = {}
        if mesh.get('dimension') == 2:
            # DP-7275. The cells of a two-dimensional run are its faces. The
            # run's record says so; a 3D run is never judged by its faces.
            options['dimension'] = 2
        if scale != 1.0:
            options['scale'] = scale
        target = self._prepare_file_destination(destination, suffix)
        with self._staged(target) as staging:
            try:
                census = _gmsh.convert_and_census(converted, staging,
                                                  **options)
            except RuntimeError as error:
                # The caller's contract is OSError/ValueError; a runtime that
                # would not start is a refusal with a reason, not a traceback.
                # EXPORT-01: the word the converter classified this failure
                # with travels with the refusal, so the reader is told the
                # conversion was interrupted rather than that the mesh is bad.
                refusal = _classified(error)
                if refusal.kind == _gmsh.MALFORMED:
                    refusal = _writer_rule(entry_id, converted, refusal)
                raise refusal from error
            problems, warnings = self._conversion_identity_problems(census, artifact)
            if problems:
                raise _writer_rule(entry_id, converted, ValueError(
                    f'{entry_id} validation failed: ' + '; '.join(problems)))
        outcome = ExportOutcome(entry_id, source, target, path_bytes(target),
                                tuple(warnings))
        # DP-244. The same four layout details DP-229 gave the authored
        # OpenFOAM export and the SU2 copy now files, through the same helper.
        # This is every MED and UNV export and the CGNS exports that take the
        # Gmsh route, so leaving it out made the history answer for the layout
        # on some formats and not others, for no reason a reader can see.
        from foammesh.core.gmsh.manifest import recorded_mesh_layout
        from foammesh.core.import_export.authored import export_layout_details
        layout = recorded_mesh_layout(artifact.get('run_manifest') or {}) or {}
        record_export_event(
            case, entry_id=entry_id, destination=target,
            total_bytes=outcome.total_bytes, warnings=outcome.warnings,
            details={'points': census.get('nodes'), 'cells': census.get('cells'),
                     'groups': list(census.get('groups') or ()),
                     'format': registry_id, 'source': 'native',
                     'run_id': artifact.get('run_id', ''),
                     **export_layout_details(
                         'accepted-run', artifact.get('run_id', ''),
                         layout.get('cores') or 1, layout.get('decomposed'))})
        return outcome

    def export_med(self, case_path: str | Path, destination: str | Path) -> ExportOutcome:
        """MED for SALOME and Code_Aster, converted from the accepted mesh."""
        return self._export_by_gmsh_conversion(case_path, destination, entry_id='med')

    def export_unv(self, case_path: str | Path, destination: str | Path) -> ExportOutcome:
        """I-DEAS Universal, converted from the accepted mesh."""
        return self._export_by_gmsh_conversion(case_path, destination, entry_id='unv')

    def export_cgns(self, case_path: str | Path, destination: str | Path) -> ExportOutcome:
        """CGNS, through whichever of the two writers this host actually has.

        Plan 31 FC-F. The VTK route is the original one and stays the
        fallback; it needs a VTK build carrying ``vtkCGNSWriter``, which
        MEASURED on this host is absent -- ``vtkmodules.vtkIOCGNSWriter`` does
        not resolve, so every CGNS export here failed its readiness check and
        the row sat disabled in the export dialog. The Gmsh writer needs no
        such module and keeps the group names, so when the case has an
        accepted Gmsh run to convert, that is the route taken.
        """
        artifact, _reason = self.gmsh_conversion_source(case_path)
        if artifact is not None or (
                _gmsh.is_available() and changed_run(case_path) is not None):
            return self._export_by_gmsh_conversion(
                case_path, destination, entry_id='cgns')
        case = Path(case_path).resolve()
        report = readiness(ExportFormat.CGNS)
        if not report.ok:
            raise ValueError('; '.join(report.errors))
        target = self._prepare_file_destination(destination, '.cgns')
        dataset = load_case_dataset(case)
        with self._staged(target) as staging:
            _cgns.write_cgns(dataset, staging)
            if path_bytes(staging) == 0:
                raise ValueError('CGNS writer produced an empty file')
        warnings = tuple(report.warnings)
        outcome = ExportOutcome(ExportFormat.CGNS.value, case, target, path_bytes(target), warnings)
        # DP-264 left this standing.  The three other export writers -- the
        # authored OpenFOAM step, the native SU2 copy and the Gmsh conversion
        # -- file the four layout details through
        # :func:`export_layout_details`; this one filed no ``details`` at all,
        # so the one page reading the one history answered for the layout on a
        # MED, a UNV or an SU2 export and answered "not recorded" on a CGNS
        # export written from the same case.
        #
        # What this route reproduces is the case's own ``constant/polyMesh``,
        # read through the VTK OpenFOAM reader.  That mesh is one piece by the
        # time it is read, whatever the run that wrote it did, so the layout
        # filed is one core and undecomposed, and the source is named with the
        # vocabulary ``_exportLayout`` already uses for pieces taken off disk.
        # The run named is the newest one the case kept, so a reader can still
        # trace the file back; a case adopted from outside FoamMesh kept none
        # and names none, which is a fact rather than a gap.
        from foammesh.core.import_export.authored import export_layout_details
        record_export_event(
            case, entry_id=outcome.entry_id, destination=target,
            total_bytes=outcome.total_bytes, warnings=warnings,
            details={'points': _dataset_count(dataset, 'GetNumberOfPoints'),
                     'cells': _dataset_count(dataset, 'GetNumberOfCells'),
                     'format': 'mesh.cgns.export',
                     **export_layout_details(
                         'mesh-on-disk', _kept_run_id(case), 1, False)})
        return outcome

    def _copy_native_su2(self, case: Path, artifact: dict,
                         destination, *, run=None,
                         notes: tuple[str, ...] = (),
                         record: bool = True, db=None) -> ExportOutcome:
        """Hand over the ``mesh.su2`` the accepted run wrote, checked twice.

        Plan 31 CP-05 item 5. Two things had to become true here. The copy is
        made only when the file still *is* the artifact the run recorded --
        hash and size, not existence -- and the copy is then read back and
        held against the boundary identity and counts the run recorded, rather
        than against "the file is not empty". A truncated copy has volume
        elements and a nonzero size; what it does not have is the run's
        marker set.
        """
        from foammesh.core.gmsh.manifest import (
            artifact_provenance_error, recorded_mesh_layout, su2_check)
        from foammesh.core.import_export.authored import export_layout_details
        from foammesh.core.mesh.census import su2_element_census

        source = Path(artifact.get('path') or '')
        problem = artifact_provenance_error(artifact)
        if problem:
            raise ValueError(
                f'the accepted Gmsh run\'s SU2 file cannot be exported: '
                f'{problem}')
        target = self._prepare_file_destination(destination, '.su2')
        with self._staged(target) as staging:
            shutil.copy2(source, staging)
            census = su2_element_census(staging)
            if not census.has_volume_elements:
                raise ValueError(
                    'SU2 validation failed: '
                    + (census.read_error
                       or f'{source.name} holds no volume elements'))
            problems, warnings = _su2_identity_problems(
                census, artifact.get('run_manifest') or {})
            # DP-8892. The file of a section that is not in the XY plane.
            flat = su2_check().area_problem(staging)
            if flat:
                problems = [*problems, flat]
            if problems:
                raise ValueError('SU2 validation failed: ' + '; '.join(problems))
        handoff = _su2_handoff(target, case_path=case, run=run,
                               notes=notes, db=db)
        outcome = ExportOutcome(ExportFormat.SU2.value, source, target,
                                path_bytes(target),
                                tuple(census.warnings) + tuple(warnings),
                                notes=tuple(notes), handoff=handoff)
        # DP-244. The layout details DP-229 gave the authored OpenFOAM export,
        # filed here too and through the same helper. This writer recorded the
        # run under its own spelling and nothing else, so an SU2 export reached
        # the history with three fewer facts than an OpenFOAM one and the page
        # that reads them had to know two vocabularies. The layout is the one
        # the accepted run recorded; a run that recorded none meshed in one
        # process, which is every Gmsh run.
        if not record:
            return outcome
        layout = recorded_mesh_layout(artifact.get('run_manifest') or {}) or {}
        record_export_event(
            case, entry_id=outcome.entry_id, destination=target,
            total_bytes=outcome.total_bytes, warnings=outcome.warnings,
            details={'points': census.point_count,
                     'elements': census.volume_count,
                     'markers': list(census.markers),
                     'source': 'native',
                     'run_id': artifact.get('run_id', ''),
                     'handoff': handoff,
                     **export_layout_details(
                         'accepted-run', artifact.get('run_id', ''),
                         layout.get('cores') or 1, layout.get('decomposed'))})
        return outcome

    def export_su2(self, case_path: str | Path, destination: str | Path, *,
                   record: bool = True, db=None) -> ExportOutcome:
        """Export the case as an SU2 native mesh, boundary markers included.

        Plan 30 WP-07 (F-08). When a Gmsh run wrote ``mesh.su2``, that file is
        the export: it is the mesh the run produced, it is the only form a
        second-order mesh has, and re-deriving one from the published polyMesh
        would hand the user a different mesh under the same name. The VTK
        writer in ``su2_export`` stays as the fallback for a Gmsh run that
        wrote no ``mesh.su2`` (one aimed at OpenFOAM, whose mesh is the
        polyMesh it published). DP-7355: where cells of that polyMesh were
        merged into polyhedra, the file is written from the mesh of the run,
        which the polyMesh was made from (:meth:`su2_run_mesh`).

        DP-5753. That fallback used to be described as "the only route a
        snappyHexMesh case has", and it was reached by one: SU2 is a Gmsh-route
        output only (Plan 28), so any other mesh is refused here, before
        anything is written, with :meth:`su2_route_refusal`'s reason.

        Plan 49 SR6 (DP-5765). Authored intent an SU2 file cannot express --
        a region interface, an internal face -- is refused, named, before
        anything is written; the result says the markers are not coupling;
        and the hand-off sidecar is written beside the ``.su2``. *db* is a
        :func:`handoff.snapshot_project` reading of the project; the purposes
        the user gave the surfaces are written from it (DP-7392).
        """
        from foammesh.core.export.su2_export import (
            Su2ExportError, validate_against, write_su2_from_case,
        )
        from foammesh.core.gmsh.manifest import accepted_run_engine
        from foammesh.core.import_export.handoff import (
            mesh_frame, su2_missing_boundaries, su2_notes)

        case = Path(case_path).resolve()
        refusal = self.su2_route_refusal(case) or self.su2_model_refusal(case)
        if refusal:
            raise ValueError(refusal)
        run = accepted_run_engine(case)
        native = self.native_su2_artifact(case)
        without = su2_missing_boundaries(case)[1]
        # DP-7741. The run's own file is the mesh as it was made; the case's
        # may have been scaled, moved or turned since, its pairs with it.
        frame = None if native is not None else mesh_frame(case)
        notes = tuple(su2_notes(run, frame)) + ((without,) if without else ())
        if native is not None:
            return self._copy_native_su2(case, native, destination,
                                         run=run, notes=notes, record=record,
                                         db=db)
        # DP-7355. The mesh Gmsh made, where cells of the one in the case were
        # merged for OpenFOAM.
        run_mesh, unreadable = self.su2_run_mesh(case)
        if unreadable:
            raise ValueError(unreadable)
        target = self._prepare_file_destination(destination, '.su2')
        with self._staged(target) as staging:
            try:
                if run_mesh is not None:
                    from foammesh.core.export.su2_from_run import (
                        write_su2_from_run)
                    from foammesh.core.gmsh.publish import publisher_source
                    report = write_su2_from_run(
                        case, publisher_source(run_mesh['path']), staging)
                else:
                    report = write_su2_from_case(case, staging)
            except Su2ExportError as error:
                raise ValueError(
                    str(error) if run_mesh is None
                    else f'{error}. {_SU2_MESH_AGAIN}') from error
            # Read the file back independently; the exporter's own count proves
            # nothing about what reached the disk. ``write_su2_from_run`` has.
            ok, problems = (True, ()) if run_mesh is not None else (
                validate_against(
                    staging, points=report.points, cells=report.elements,
                    boundary_faces=report.marker_elements, case=case))
            if not ok:
                raise ValueError('SU2 validation failed: ' + '; '.join(problems))
        if run_mesh is not None:
            notes += (_SU2_WHOLE_CELLS.format(
                run=run_mesh['run_id'],
                cells=count_text(report.elements, 'cell')),)
        handoff = _su2_handoff(target, case_path=case, run=run,
                               notes=notes, db=db, frame=frame)
        # DP-7277. What the writer had to say, and that a 2D OpenFOAM case is
        # a solid slab in this file, were dropped here.
        warnings = tuple(report.warnings) + _one_cell_thick_warning(case)
        outcome = ExportOutcome(ExportFormat.SU2.value, case, target,
                                path_bytes(target), warnings, notes=notes,
                                handoff=handoff)
        if not record:
            return outcome
        record_export_event(case, entry_id=outcome.entry_id, destination=target,
                            total_bytes=outcome.total_bytes,
                            warnings=outcome.warnings,
                            details={'points': report.points,
                                     'elements': report.elements,
                                     'markers': list(report.markers),
                                     'handoff': handoff,
                                     **({'run_id': run_mesh['run_id']}
                                        if run_mesh is not None else {})})
        return outcome

    def export_foammesh_su2(self, case_path: str | Path,
                            destination: str | Path, *, db=None,
                            foamcad: dict | None = None,
                            provenance: dict | None = None,
                            deliver=None, exported: dict | None = None,
                            check=None) -> dict:
        """Write the SU2 mesh as one encrypted ``.foammesh`` (R16).

        ``plans/FOAMCAD_HANDOFF_2_FOAMMESH_SIDE.md``: a case whose target
        solver is SU2 hands SU2Flow its mesh in the same file type FoamFlow
        reads. The SU2 export (:meth:`export_su2`, with every refusal it
        makes) writes the ``.su2`` and its version 1 sidecar into a folder
        beside the destination; the packer measures the mesh, builds the
        version 2 manifest and writes the one file; the folder is removed
        whatever happens. Only the ``.foammesh`` is recorded in the history.

        *db* is a :func:`handoff.snapshot_project` reading of the project
        (taken on the thread that owns it); *foamcad* and *provenance* go to
        :func:`foammesh_export.pack_su2`. *deliver* (DP-7036) is called with
        the written file and keeps it in the project file; it answers
        ``{path, ...}``, and that path is what the history and the answer
        name.

        DP-7843. *exported* is the answer of an :meth:`export_su2` made
        already, whose file is packed as it is (and left to its owner);
        *check* is called while the file is packed, and what it raises ends
        the export.
        """
        from foammesh.core.import_export import foammesh_export
        from foammesh.core.mesh import su2_details

        case = Path(case_path).resolve()
        destination = Path(destination)
        if destination.suffix.lower() != foammesh_export.SUFFIX:
            raise ValueError(
                f'a FoamMesh file is named <name>{foammesh_export.SUFFIX}; '
                f'{destination.name} is not. Nothing has been exported.')
        if destination.exists() or destination.is_symlink():
            raise ValueError(
                f'export destination already exists: {destination}. Choose '
                f'a new file name; nothing has been exported.')
        if not destination.parent.is_dir():
            raise ValueError(
                f'the folder {destination.parent} does not exist, so '
                f'{destination.name} cannot be written there. Nothing has '
                f'been exported.')
        staging = long_paths.beside(destination, 'staging')
        staging.mkdir()
        try:
            if exported is None:
                outcome = self.export_su2(
                    case, staging / su2_name_in(destination),
                    record=False, db=db)
                su2, warned, notes = (
                    outcome.destination, outcome.warnings, outcome.notes)
            else:
                su2, warned, notes = (
                    Path(exported['destination']),
                    exported.get('warnings') or (),
                    exported.get('notes') or ())
            two_dimensional = su2_details.dimension(su2) == 2
            try:
                packed = foammesh_export.pack_su2(
                    su2, destination, source_case=case, db=db,
                    foamcad=foamcad, provenance=provenance, check=check)
            except foammesh_export.FoamMeshExportError as error:
                raise ValueError(error.message) from error
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        kept = None
        if deliver is not None:
            kept = deliver(destination)
            destination = Path(kept['path'])
            # DP-7765. The project went into the file after it was packed.
            packed = replace(packed, path=destination,
                             total_bytes=destination.stat().st_size)
        handoff = packed.summary()
        # DP-7277. The SU2 export's own warnings, then the packer's.
        warnings = list(dict.fromkeys(
            [*warned, *(handoff.get('warnings') or ())]))
        entry = record_export_event(
            case, entry_id=foammesh_export.ENTRY_ID, destination=destination,
            total_bytes=packed.total_bytes,
            warnings=warnings,
            details={'entry_point': 'su2_export', 'handoff': handoff,
                     'notes': list(notes)})
        return {'destination': str(destination),
                'history_entry_id': entry.entry_id,
                'total_bytes': packed.total_bytes,
                'two_dimensional': two_dimensional,
                'warnings': warnings,
                'notes': list(notes),
                'handoff': handoff,
                **({'project_file': kept} if kept is not None else {})}

    def export_gmsh(self, case_path: str | Path, destination: str | Path) -> ExportOutcome:
        """Write the published polyMesh as ``.msh``, patch names included.

        Plan 31 DP-23. This route used to convert the case through a legacy
        ASCII ``.vtk`` intermediate, which has nowhere to put a boundary name.
        MEASURED 2026-09-06 on ``tests/fixtures/cases/single_hex``, whose
        ``polyMesh/boundary`` names one patch ``walls``: the file that landed
        read back as ``{"nodes": 8, "cells": 1, "groups": []}`` and was
        reported as a success with a byte count. The intermediate is now MSH
        2.2 with ``$PhysicalNames`` (see
        :mod:`foammesh.core.export.msh_interchange`), and the same fixture
        comes back ``{"nodes": 8, "cells": 1, "groups": ["walls"]}``.

        The byte count is no longer what the export is checked by. The file is
        reopened in a fresh Gmsh session and held against the counts and the
        patch names that went in -- the guard the MED and UNV exports already
        run, given the expectation a case with no Gmsh run can still supply.
        """
        case = Path(case_path).resolve()
        report = readiness(ExportFormat.GMSH)
        if not report.ok:
            raise ValueError('; '.join(report.errors))
        target = self._prepare_file_destination(destination, '.msh')
        artifact, _reason = self.gmsh_conversion_source(case)
        if artifact is not None:
            return self._copy_native_msh(case, artifact, target, report)
        run = changed_run(case)
        if run is not None:
            return self._export_changed_mesh(
                case, target, run, entry_id=ExportFormat.GMSH.value,
                registry_id='mesh.gmsh.export',
                warnings=tuple(report.warnings))
        written, census, identity_warnings = self._convert_case_mesh(
            case, target, entry_id='gmsh')
        warnings = tuple(report.warnings) + tuple(identity_warnings)
        outcome = ExportOutcome(ExportFormat.GMSH.value, case, target, path_bytes(target), warnings)
        record_export_event(case, entry_id=outcome.entry_id, destination=target,
                            total_bytes=outcome.total_bytes, warnings=warnings,
                            details={'points': census.get('nodes'),
                                     'cells': census.get('cells'),
                                     'groups': list(census.get('groups') or ()),
                                     'boundary_faces': written.boundary_faces})
        return outcome

    def _convert_case_mesh(self, case: Path, target: Path, *, entry_id: str,
                           regions=None, scale: float = 1.0,
                           msh_format=None) -> tuple:
        """Write *target* from ``constant/polyMesh`` through Gmsh, checked.

        ``(what was written, census of the file, warnings)``.
        """
        interior, patches = load_case_blocks(case)
        options = {'scale': scale} if scale != 1.0 else {}
        with self._staged(target) as staged_target:
            from foammesh.support import temp_folders
            with tempfile.TemporaryDirectory(
                    prefix='gmsh-', dir=temp_folders.session_folder()) as work:
                written = write_msh_interchange(
                    interior, patches, Path(work) / 'mesh.msh',  # DP-8280: a MED says it
                    regions=regions)
                # DP-7485. The counts can be right and the mesh another one.
                problems = msh_problems(case, written.path)
                if problems:
                    raise ValueError(f'{entry_id} validation failed: '
                                     + '; '.join(problems))
                kept = msh_format is not None and (
                    msh_format[0] >= 4 or
                    msh_format[0] >= 2 and written.all_named)
                if kept:
                    options['msh_format'] = msh_format
                try:
                    census = _gmsh.convert_and_census(
                        written.path, staged_target,
                        save_all=not written.all_named, **options)
                except RuntimeError as error:
                    # The caller's contract is OSError/ValueError; a runtime
                    # that would not start is a refusal with a reason.
                    refusal = _classified(error)
                    if refusal.kind == _gmsh.MALFORMED:
                        refusal = _writer_rule(entry_id, written.path, refusal)
                    raise refusal from error
            if path_bytes(staged_target) == 0:
                raise ValueError('Gmsh writer produced an empty file')
            problems, warnings = self._identity_problems(
                census, nodes=written.nodes, cells=written.cells,
                names=written.groups, wrote='the published mesh holds',
                recorded='the published mesh names no patches')
            if entry_id == ExportFormat.GMSH.value:
                problems += msh_problems(case, staged_target, scale=scale)
            if problems:
                raise ValueError(
                    f'{entry_id} validation failed: ' + '; '.join(problems))
        if msh_format is not None and not kept:
            warnings = (*warnings, (
                f'the file is MSH 4.1, not the MSH {msh_format[0]:g} chosen '
                'for the run: that version would lose the names of this mesh'))
        return written, census, tuple(warnings)

    def _export_changed_mesh(self, case: Path, target: Path, run: dict, *,
                             entry_id: str, registry_id: str,
                             warnings: tuple = ()) -> ExportOutcome:
        """DP-7500. The mesh in the case, when it is not *run*'s any more.

        Scale, Translate, Rotate, a repair, Restore and an import change
        ``constant/polyMesh`` and leave the run's ``mesh.msh`` as it was. The
        file is then written from the polyMesh, with the patch names it has
        now, the region names it still knows, and in the unit the files of
        this case are written in.
        """
        from foammesh.core.import_export.authored import export_layout_details

        run_id = run.get('run_id', '')
        regions, lost = region_cells(case, run)
        chosen = ({'msh_format': msh_file_format(run.get('path'))}
                  if entry_id == ExportFormat.GMSH.value else {})
        try:
            written, census, found = self._convert_case_mesh(
                case, target, entry_id=entry_id, regions=regions,
                scale=self._file_units_per_metre(case), **chosen)
        except MshInterchangeError as error:
            raise ValueError(
                f'{changed_note(run_id)}, so {entry_id} is written from the '
                f'mesh in the case, and it cannot be: {error} '
                f'{_CHANGED_WAY_OUT}.') from error
        if lost:
            warnings += (
                'the mesh in the case no longer says which cells belong to '
                + names_text(lost)
                + ', so the file does not name them',)
        warnings = (*warnings, *found,
                    *_one_cell_thick_warning(case, _ONE_CELL_THICK))
        outcome = ExportOutcome(
            entry_id, case, target, path_bytes(target), warnings,
            notes=(f'Written from the mesh in the case: '
                   f'{changed_note(run_id)}.',))
        record_export_event(
            case, entry_id=entry_id, destination=target,
            total_bytes=outcome.total_bytes, warnings=warnings,
            details={'points': census.get('nodes'),
                     'cells': census.get('cells'),
                     'groups': list(census.get('groups') or ()),
                     'boundary_faces': written.boundary_faces,
                     'format': registry_id, 'source': 'derived',
                     **export_layout_details('mesh-on-disk', run_id, 1,
                                             False)})
        return outcome

    def _copy_native_msh(self, case: Path, artifact: dict, target: Path,
                         report) -> ExportOutcome:
        """Hand over the accepted run's own ``mesh.msh`` rather than rebuild it.

        EXPORT-01. The run wrote this file, read it back in a fresh session
        and recorded its hash and its byte count;
        :meth:`gmsh_conversion_source` has just held the file on disk against
        both, so the mesh being asked for is the mesh that is already there.
        Rebuilding it -- polyMesh to interchange to a Gmsh process and back --
        is a second chance to fail at something a copy cannot get wrong, and
        the measured export that died at exit 3221225786 died in exactly that
        process. What is filed says ``reused`` so that a reader can tell a
        copy from a conversion without measuring the file.

        The same shape :meth:`_copy_native_su2` files for the SU2 mesh, for
        the same reason: one history, one vocabulary.
        """
        source = Path(artifact.get('path') or '')
        with self._staged(target) as staging:
            shutil.copy2(source, staging)
            if path_bytes(staging) == 0:
                raise ValueError(
                    f'the mesh of the accepted Gmsh run is empty: {source}')
        statistics = dict(
            (artifact.get('run_manifest') or {}).get('statistics') or {})
        mesh = dict(statistics.get('mesh') or {})
        identity = _recorded_msh_identity(statistics)
        groups = [str(name).strip()
                  for name in (dict(identity.get('expected') or {}).get('groups')
                               or identity.get('groups') or ())
                  if str(name).strip()]
        outcome = ExportOutcome(ExportFormat.GMSH.value, source, target,
                                path_bytes(target), tuple(report.warnings))
        from foammesh.core.gmsh.manifest import recorded_mesh_layout
        from foammesh.core.import_export.authored import export_layout_details
        layout = recorded_mesh_layout(artifact.get('run_manifest') or {}) or {}
        record_export_event(
            case, entry_id=outcome.entry_id, destination=target,
            total_bytes=outcome.total_bytes, warnings=outcome.warnings,
            details={'points': mesh.get('nodes'), 'cells': mesh.get('cells'),
                     'groups': groups, 'source': 'reused',
                     'run_id': artifact.get('run_id', ''),
                     **export_layout_details(
                         'accepted-run', artifact.get('run_id', ''),
                         layout.get('cores') or 1, layout.get('decomposed'))})
        return outcome

    @staticmethod
    def staging_path(target: Path, token: str) -> Path:
        """Where an export of *target* is written until it is good.

        DP-7746. With a *token* of its own a caller that stops the process
        of an export knows which file it left.
        """
        return long_paths.beside(
            target, 'export', token=token, suffix=target.suffix,
            deepest=len('.part.d/mesh.cgns'))

    @contextmanager
    def _staged(self, target: Path):
        """Write beside the destination; move it into place only when good.

        Plan 31 CP-05 item 7 -- an export has to be atomic from where the user
        stands. MEASURED before this: every writer wrote straight into the
        path the user named and unlinked it again if validation failed, so a
        rejected or interrupted export left a half-written mesh sitting under
        the name the user chose, looking like the export that never happened.
        The staging file keeps the user's own suffix, because the Gmsh and
        CGNS writers decide their format from it.
        """
        staging = self.staging_path(
            target, self._staging_id or uuid.uuid4().hex)
        try:
            yield staging
            replace_retrying(staging, target)
        except BaseException:
            staging.unlink(missing_ok=True)
            raise

    @staticmethod
    def _prepare_file_destination(destination: str | Path, suffix: str) -> Path:
        target = Path(destination).resolve()
        if target.suffix.lower() != suffix:
            raise ValueError(f'export destination must end in {suffix}')
        if target.exists():
            raise FileExistsError(f'export destination already exists: {target}')
        target.parent.mkdir(parents=True, exist_ok=True)
        return target
