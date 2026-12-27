"""Headless service for the authored OpenFOAM export pipeline.

The desktop supplies only a destination and optional 2-D extrusion options;
case configuration, filesystem layout, parallel settings, utility execution,
and history are owned here rather than by the view.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import json
import logging
import re
import shutil
import uuid
from pathlib import Path

from foammesh.support.openfoam.constants import CASE_DIRECTORY_NAME, Directory
from foammesh.support.openfoam.polymesh import isPolyMesh, removeVoidBoundaries
from foammesh.support.utils import move_retrying, rmtree
from resources import resource

from foammesh.core.engine.interface_intent import joined_bodies
from foammesh.core.import_export import path_bytes, record_export_event
from foammesh.core.import_export.service import mesh_content_mark
from foammesh.core.import_export import couplings as couplings_module
from foammesh.core.import_export import zone_split
from foammesh.core.import_export.split_leftovers import SplitLeftovers
from foammesh.core.import_export import jump_surfaces, placement
from foammesh.core.import_export.handoff import (
    HandoffVerificationError, _region_records, extrusion_sides,
    imported_mesh, inside_points, project_document, read_boundary,
    snapshot_project, spoken_notes, write_openfoam_handoff)
from foammesh.core.geometry.surface_work import _short_turns
from foammesh.core.import_export.region_zones import (
    CELL_ZONES, RegionZoneError, SPLIT_CELL_ZONES,
    decomposed_region_plan, keep_cell_zones, name_solid_zones, nest_zones,
    prepare_region_zones, recover_cell_zones, region_zones_dict,
    require_solid_zones, restore_cell_zones, set_zones_aside,
    zones_for_the_split)
from foammesh.core.import_export.inner_zones import (
    touched_regions, zone_names_of, zones_by_region)
from foammesh.core.import_export.export_regions import (
    are_solids, display_name, export_regions, region_words)
from foammesh.core.export.source_mesh import cells_without_volume
from foammesh.core.mesh import mesh_stage, transform_record
from foammesh.core.mesh.extrusion_options import (
    ExtrudeModel, RegionSidesError, SameSidesError, require_side_on_plane,
    wedge_axis, wedge_sides_problem)
from foammesh.core.quality import asked_zones
from foammesh.core.quantities import agreeing, count_text, names_text
from foammesh.core.run_result import read_failure_cause
from foammesh.db.configurations_schema import CFDType, RegionType
from foammesh.openfoam.file_system import FileSystem
from foammesh.openfoam.constant.region_properties import RegionProperties
from foammesh.core.jobs import JobRequest, JobStatus, pipeline_cancel
from foammesh.core.jobs.stage_snapshots import carry_level0_edge
from foammesh.core.openfoam_runtime import LaunchProfileError
from foammesh.openfoam.system.collapse_dict import CollapseDict
from foammesh.openfoam.system.extrude_mesh_dict import ExtrudeMeshDict
from foammesh.openfoam.system.create_zones_dict import CreateZonesDict, surfaceFileName
from foammesh.settings.local_settings import LocalSettings
from foammesh.core.gmsh.manifest import accepted_run_layout
from foammesh.openfoam import decomposition
from foammesh.openfoam.working_format import ascii_fixups, working_case_binary

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _WrittenCase:
    """What one authored export left at its destination.

    ``handoff`` is the version 1 sidecar's summary, or ``None`` when the
    caller writes the manifest itself; ``layout`` the four facts every
    export files about the processor layout it reproduced.
    """

    handoff: dict | None
    couplings: object
    db: object
    layout: dict
    #: DP-6678. What createNonConformalCouples reported for each couple it
    #: made (``couplings.coverage_summary``), in its order.
    coverage: tuple = ()
    #: DP-7074. The manifest's ``meshLayout``: the run's cores and method,
    #: and that the export holds the joined mesh only.
    mesh_layout: dict | None = None
    #: DP-7225. The fingerprint of the case's own mesh when the export holds
    #: that mesh unchanged in shape: one region, copied (not split, joined,
    #: extruded or coupled), only rewritten as text, given its cell zones
    #: and its empty patches dropped. checkMesh measures the same figures on
    #: both, so the case's stored report describes the exported mesh. Empty
    #: when any step changed the mesh.
    kept_from: str = ''
    #: DP-7502. The surfaces a 2D export made its two sides of
    #: (``handoff.extrusion_sides``).
    extrusion: tuple = ()
    #: DP-8034. One sentence for each body asked for as a cell zone that the
    #: mesh holds no cells for (``asked_zones.export_notes``).
    missing_zones: tuple = ()


@dataclass(frozen=True)
class _ExportLayout:
    """The processor layout one export has to reproduce.

    Shaped like the legacy parallel environment -- ``isParallelOn`` and
    ``np`` -- so the staging step and the launch helper below are unchanged by
    where the answer now comes from.
    """

    cores: int
    run_id: str = ''
    source: str = 'legacy-parallel-dialog'

    def np(self) -> int:
        return max(1, int(self.cores))

    def isParallelOn(self) -> bool:
        return int(self.cores) > 1


#: DP-9296. Source meshes (content fingerprints) whose cells were all found
#: to have a volume: the second export of one press does not read it again.
_CELLS_HAVE_VOLUME: set[str] = set()


#: The time directory every export step moves the mesh through.
OUTPUT_TIME = 4

#: DP-5749. The ``topoSet`` dictionary a decomposed region split is zoned by.
REGION_ZONES_DICT = 'topoSetDict.foammesh-regions'


def _removeRegionZoneFile(path) -> None:
    """Remove one thing written for the region split, file or folder.

    A ``cellZones`` written over the mesher's own (DP-5751) gives the
    mesher's back.
    """
    path = Path(path)
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    else:
        restore_cell_zones(path)


def _removeRegionZoneFiles(paths) -> None:
    """Remove everything written for the region split, whatever is refused.

    DP-7806. One that could not be removed left every one after it, and with
    them the zones of the mesh's other pieces.
    """
    refused = None
    for path in paths:
        try:
            _removeRegionZoneFile(path)
        except OSError as error:
            refused = refused or error
    if refused is not None:
        raise refused


async def _offTheLoop(work, *args, undo=None, **kwargs):
    """Read a mesh, or write beside it, without holding the window.

    DP-8353. The desktop's loop is the window's own: at 337 thousand cells
    each stretch of such reading held it for more than three seconds. The
    work runs in a thread that hands over often. When the export is cancelled
    its end is awaited first, so that what it wrote is known and removed;
    *undo* is given what it returned.
    """
    def run():
        with _short_turns():
            return work(*args, **kwargs)
    task = asyncio.ensure_future(asyncio.to_thread(run))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait({task})
        if undo is not None and not task.exception():
            undo(task.result())
        raise


def _setNames(folder):
    """The names in a ``polyMesh/sets`` folder, ``None`` where there is none."""
    folder = Path(folder)
    try:
        return {item.name for item in folder.iterdir()}
    except OSError:
        return None


def _setsMadeSince(before) -> list:
    """What stands in each ``sets`` folder now and did not in *before*.

    DP-6678. MEASURED (``plans/evidence/dp6678/zones/
    export_leftovers_snappy_rotor_cht_as_it_was.json``, export 3): the
    region split of a decomposed case removed each processor's whole
    ``polyMesh/sets``, and with it the ``wrongFaces`` set snappyHexMesh had
    written there. Only the sets ``topoSet`` made for the split go: the
    folder itself where there was none, otherwise each new name in it.
    """
    made = []
    for folder, names in before.items():
        if names is None:
            if Path(folder).exists():
                made.append(Path(folder))
            continue
        made.extend(Path(folder) / name
                    for name in sorted((_setNames(folder) or set()) - names))
    return made


def _writeRegionSolvers(case_root, regions) -> None:
    """DP-5754. Name every region and its solver in ``system/controlDict``.

    OpenFOAM 13's ``-allRegions`` utilities (``reconstructPar``,
    ``decomposePar``) and ``foamMultiRun`` read the region list from
    ``regionSolvers``, not from ``constant/regionProperties``; without it they
    exit before reading a mesh.
    """
    control_dict = Path(case_root) / Directory.SYSTEM_DIRECTORY_NAME / 'controlDict'
    entries = ''.join(
        f'    {region.value("name")} '
        f'{"solid" if region.value("type") == RegionType.SOLID.value else "fluid"};\n'
        for region in regions.values())
    text = control_dict.read_text(encoding='utf-8') if control_dict.exists() else ''
    control_dict.parent.mkdir(parents=True, exist_ok=True)
    control_dict.write_text(
        text.rstrip() + f'\n\nregionSolvers\n{{\n{entries}}}\n', encoding='utf-8')


def _exportedMeshes(exported, regions) -> dict:
    """``{region: polyMesh/boundary}`` of the exported case (``None`` alone
    for a single-region case)."""
    if len(regions) <= 1:
        return {None: exported.boundaryFilePath()}
    return {region.value('name'): exported.boundaryFilePath(region.value('name'))
            for region in regions.values()}


def _emptyPatchesToKeep(exported, regions, db, source_case) -> frozenset:
    """DP-8090. The patches snappyHexMesh left with no faces, when Keep
    patches is On: the export dropped them, whatever the option said.

    Read before a later step makes empty patches of its own. A mesh of
    several regions keeps none: splitMeshRegions makes the patches of each
    region again, and which region an empty one belongs to is not known.
    """
    from foammesh.core.import_export.foammesh_records import engine_of

    if len(regions) > 1 or engine_of(db, source_case) != 'snappy':
        return frozenset()
    empty = frozenset(entry['name'] for entry
                      in read_boundary(exported.polyMeshPath())
                      if not entry.get('nFaces'))
    if not empty:
        return empty
    value = db.getValue('snappyAdvanced/keepPatches')
    return empty if getattr(value, 'value', value) == 'on' else frozenset()


def _leaveOutEmptyZones(exported, regions, project, source_case) -> None:
    """DP-8965. The face zones that only named cells for snappyHexMesh."""
    from foammesh.core.import_export.foammesh_records import engine_of
    from foammesh.core.import_export.handoff import _foam_word
    from foammesh.core.mesh import empty_zones

    try:
        if engine_of(project, source_case) != 'snappy':
            return
        rows = (project_document(project).get('geometry') or {}).values()
        names = {name for row in rows if (name := row.get('name'))}
        names |= {_foam_word(name) for name in names}
        empty_zones.leave_out(
            _exportedPolyMeshes(exported, regions).values(),
            cell_zones=names, own=names)
    except Exception:  # noqa: BLE001 - an empty zone changes no cell
        logger.warning('empty face zones not left out', exc_info=True)


def _exportedPolyMeshes(exported, regions) -> dict:
    """``{region: polyMesh directory}`` of the exported case (``None``
    alone for a single-region case). DP-6678 (R19)."""
    return {region: Path(path).parent
            for region, path in _exportedMeshes(exported, regions).items()}


def _strayFaces(exported, regions, project, case_path) -> list[str]:
    """DP-8948. The faces of a region on a boundary of another one go to its
    own boundary beside them; what is said of those that stay."""
    from foammesh.core.mesh import stray_faces

    try:
        return stray_faces.in_the_split(
            _exportedPolyMeshes(exported, regions),
            stray_faces.owned_boundaries(project_document(project),
                                         case_path))
    except Exception:  # noqa: BLE001 - the mesh is as the split left it
        logger.warning('stray faces not looked for', exc_info=True)
        return ['Whether a region holds faces of the boundary of another '
                'region was not checked: the exported mesh could not be '
                'read.']


def _requireSidesOfEveryRegion(regions, boundaries) -> None:
    """DP-7745. Every region of a 2D export is extruded, and each one once.

    A region left out was exported in 3D beside the 2D ones, a region the
    case has not was handed to extrudeMesh, and of two entries for the only
    region the second was dropped.
    """
    named = [region for region, _source, _exposed in boundaries]
    if len(regions) < 2:
        if len(boundaries) > 1:
            raise RegionSidesError(
                'The mesh is one region, so a 2D export takes one entry '
                f'of boundaries; {len(boundaries)} were given.')
        return
    shown = {str(region.value('name')): display_name(region)
             for region in regions.values()}
    several = 'The mesh has several regions, and a 2D export extrudes each: '
    unknown = [name for name in dict.fromkeys(named) if name not in shown]
    if unknown:
        raise RegionSidesError(
            f'{several}no region is called {_quoted(unknown)}. The regions '
            f'are {_quoted(shown.values())}.')
    missing = [name for word, name in shown.items() if word not in named]
    if missing:
        raise RegionSidesError(
            f'{several}no side is given for {_quoted(missing)}. Give the '
            'side to extrude from for each region.')
    twice = [shown[word] for word in dict.fromkeys(named)
             if named.count(word) > 1]
    if twice:
        raise RegionSidesError(
            f'{several}more than one entry is given for {_quoted(twice)}. '
            'Give one for each region.')


def _requireTwoSidesOfAWedge(regions, boundaries, options) -> None:
    """DP-8000. Refuse a wedge given one boundary as both of its sides."""
    if getattr(options, 'model', None) is not ExtrudeModel.WEDGE:
        return
    shown = {str(region.value('name')): display_name(region)
             for region in regions.values()}
    for region, source, exposed in boundaries:
        problem = wedge_sides_problem(source, exposed, (
            shown.get(region, region) if len(regions) > 1 else ''))
        if problem:
            raise SameSidesError(problem)


def _quoted(names) -> str:
    return names_text(f'"{name}"' for name in names)


def _requireSidesOnPlanes(case_root, parallel, boundaries, options) -> None:
    """DP-7742. Refuse a 2D mesh from a boundary OpenFOAM reads wrongly."""
    model = getattr(options, 'model', None)
    if not isinstance(model, ExtrudeModel):
        return
    places = ([_mesh_at(Path(case_root) / f'processor{index}')
               for index in range(parallel.np())]
              if parallel.isParallelOn() else [_mesh_at(case_root)])
    pieces = [place / Directory.POLY_MESH_DIRECTORY_NAME
              for place in places if place is not None]
    for _region, source, _exposed in boundaries:
        require_side_on_plane(pieces, source, model)


def _outwardOptions(exported, regions, boundary, options):
    """DP-7486. *options* with the wedge axis pointing the way that extrudes
    out of the exported mesh; the wedge is the same either way."""
    if getattr(options, 'model', None) is not ExtrudeModel.WEDGE:
        return options
    region, source, _exposed = boundary
    meshes = _exportedPolyMeshes(exported, regions)
    return replace(options, axis=wedge_axis(
        meshes.get(region) or meshes[None], source, options.point,
        options.axis, options.angle))


def _refuseCellsWithoutVolume(exported, regions) -> None:
    """DP-7486. No solver runs a mesh with a cell of zero or negative volume."""
    for region, directory in _exportedPolyMeshes(exported, regions).items():
        count = cells_without_volume(directory)
        if count:
            where = f' of the region {region}' if region else ''
            raise RuntimeError(
                f'{count_text(count, "cell")}{where} '
                f'{agreeing(count, "has", "have")} no volume or '
                f'{agreeing(count, "is", "are")} inside out, and no solver '
                'can run that mesh; nothing has been exported')


def _coupleLabels(zone_splits, jump_splits) -> dict:
    """DP-6678. How a sentence names each couple the export made itself:
    ``{dictionary entry: 'Interface rotor'}``, as their own refusals do."""
    labels = {}
    for words, key, splits in (('Interface', 'relation_name', zone_splits),
                               ('Jump surface', 'surface', jump_splits)):
        for item in splits or ():
            extra = getattr(item, 'extra', None) or {}
            name = str(getattr(item, 'name', '') or '')
            if name:
                labels[name] = f'{words} {extra.get(key) or name}'
    return labels


def _coverageNotes(coverage) -> list[str]:
    """DP-6678. What the export says of its couples: one sentence for
    each that joined with low coverage or was not reported on."""
    return [str(item['note']) for item in coverage or ()
            if isinstance(item, dict) and item.get('note')]


def _legacyInterfaceNames(db) -> list[str]:
    """Surfaces still typed ``interface`` by hand, with no role.

    Plan 49 SR1 leaves such a surface unresolved: it was written as a cyclic
    pair (DP-5784), which is not a wall, a region interface or a periodic
    connection, and what it was meant to be cannot be read from it.
    """
    names = []
    for element in db.getElements(
            'geometry', lambda _i, e: e['cfdType'] == CFDType.INTERFACE.value
    ).values():
        try:
            role = element.value('surfaceRole')
        except Exception:  # noqa: BLE001 - a row saved before roles existed
            role = None
        role = getattr(role, 'value', role)
        if not role:
            names.append(element.value('name'))
    return names


def _refuseLegacyInterfaces(exported, regions, db) -> None:
    """DP-5760. Refuse a mesh still holding a hand-ticked interface's sides.

    The export used to join ``<name>`` and ``<name>_slave`` into a cyclic
    pair with ``createPatch`` (DP-5784), which carries flow straight through
    the sheet; without it they are two open patches and flow leaks out of
    the domain through them. Neither is what was drawn. The snappy writer
    now refuses an interface with no role; a mesh made before it is refused
    here, with the remedy, rather than exported either way.
    """
    wanted = _legacyInterfaceNames(db)
    if not wanted:
        return
    found = {region: set(couplings_module.boundary_names(path))
             for region, path in _exportedMeshes(exported, regions).items()}
    for name in wanted:
        where = sorted(str(region or 'the mesh') for region, names
                       in found.items()
                       if name in names or f'{name}_slave' in names)
        if where:
            raise RuntimeError(
                f'Surface {name}: it is an interface ticked by hand, and its '
                f'two sides are in {", ".join(where)} as patches with no '
                'coupling — the export no longer joins them into a cyclic '
                'pair, which let flow through the sheet. Choose what it is '
                '(a blocking baffle, a region interface with its two regions, '
                'or one side of a periodic pair), mesh again, then export.')


def _mesh_at(root, output_time: int = OUTPUT_TIME):
    """The directory under *root* holding a finished mesh, or ``None``.

    *root* is a case directory or one processor case of it. The search order
    is ``AuthoredExportService._meshSourcePath``'s, whose docstring says why
    both places are looked in; it lives at module level so that the layout
    question below can be answered about a case on disk, with no export
    service and no ``FileSystem`` in hand.
    """
    root = Path(root)
    for time in range(output_time - 1, 0, -1):
        candidate = root / str(time)
        if isPolyMesh(candidate / Directory.POLY_MESH_DIRECTORY_NAME):
            return candidate

    constant = root / Directory.CONSTANT_DIRECTORY_NAME
    if isPolyMesh(constant / Directory.POLY_MESH_DIRECTORY_NAME):
        return constant

    return None


def _case_root(case_path) -> Path:
    """Where this case's OpenFOAM directories live.

    A case saved by this product keeps them at its own root; an adopted one
    keeps them under ``case/``. One rule, read by the export and by the count
    of mesh pieces below, so the two cannot answer about different trees.
    """
    case_path = Path(case_path)
    return (case_path if (case_path / 'constant').is_dir()
            else case_path / CASE_DIRECTORY_NAME)


def _requireEmptyDestination(destination) -> None:
    """Refuse a destination that already holds something (DP-562).

    The exported case is written by replacing its root folder, and that root
    is the destination itself, so a folder with anything in it would be
    emptied. The file writers refuse an existing file the same way.
    """
    destination = Path(destination)
    if destination.exists() and (not destination.is_dir()
                                 or any(destination.iterdir())):
        raise RuntimeError(
            f'export destination already exists: {destination}. '
            f'Choose a new folder name; nothing has been exported.')


def _writeRegionCollapseDict(exported, region_name: str) -> None:
    """DP-6562. ``collapseDict`` in ``system`` and in ``system/<region>``.

    ``collapseEdges -region R`` reads its dictionary through the region mesh,
    whose ``dbDir`` is the region name, so the file it opens is
    ``system/R/collapseDict`` -- the same rule ``createZones -region`` follows
    (``CreateZonesDict.setRegion``). The copy in ``system`` is kept beside it.
    """
    written = CollapseDict(exported).create()
    source = Path(written.fullPath())
    target = Path(exported.caseRoot()) / 'system' / region_name / 'collapseDict'
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)


def _removeExportedCase(destination, *, keep_folder: bool) -> None:
    """DP-6564. Remove what a failed export wrote at *destination*.

    The destination was empty or absent when the export began
    (``_requireEmptyDestination``), so everything in it is this export's.
    ``keep_folder`` leaves the (now empty) folder that was there before.
    """
    destination = Path(destination)
    if destination.is_symlink() or not destination.exists():
        return
    if not destination.is_dir():
        destination.unlink(missing_ok=True)
        return
    if keep_folder:
        for item in destination.iterdir():
            if item.is_dir() and not item.is_symlink():
                shutil.rmtree(item, ignore_errors=True)
            else:
                item.unlink(missing_ok=True)
    else:
        shutil.rmtree(destination, ignore_errors=True)
        # DP-6678. MEASURED on a refused export in the window: the case was
        # removed and its folder stayed, empty. A utility that has just run
        # in the destination (createNonConformalCouples, through WSL) keeps
        # the folder in use for a moment after it ends, about 0.15 s, and
        # the removal above passes over what it cannot remove. The folder
        # is asked for again. DP-8755: a program stopped by a Cancel kept
        # it for longer than the second this waited.
        import time
        deadline = time.monotonic() + _FOLDER_RELEASE_SECONDS
        while destination.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
            shutil.rmtree(destination, ignore_errors=True)


#: DP-6678. How long a failed export waits for its folder to be let go.
_FOLDER_RELEASE_SECONDS = 10.0


def _extrusionBoundaries(boundaries, options) -> list:
    """The ``(region, source patch, exposed patch)`` triples of a 2-D export.

    DP-6560. Checked before the export starts: with extrusion options at least
    one triple of three names, each a non-empty string. Without options the
    boundaries are not read, as before.
    """
    if options is None:
        return list(boundaries or ())
    if isinstance(boundaries, (str, bytes)) or not isinstance(
            boundaries, (list, tuple)):
        raise ValueError(
            'a 2-D export needs boundaries: a list of [region, source patch, '
            'exposed patch]; nothing has been exported.')
    triples = []
    for item in boundaries:
        if (not isinstance(item, (list, tuple)) or len(item) != 3
                or not all(isinstance(name, str) and name for name in item)):
            raise ValueError(
                f'a 2-D export boundary is [region, source patch, exposed '
                f'patch], three names; got {item!r}. Nothing has been '
                f'exported.')
        triples.append(tuple(item))
    if not triples:
        raise ValueError(
            'A 2D mesh is extruded from a boundary of the mesh, and none was '
            'chosen. Select the boundary of the mesh, or of each of its '
            'regions, and export again. Nothing has been exported.')
    return triples


def _mesh_pieces(case_path) -> int:
    """How many pieces the mesh in this case is written in; 0 for no mesh.

    Counted the way the copy step reads them, one processor case at a time
    from zero, so a case that holds ``processor0`` and ``processor1`` answers
    two and an undecomposed case answers one. A case with no mesh anywhere
    answers zero, which is not a layout and corrects nothing.
    """
    case_root = _case_root(case_path)
    pieces = 0
    while _mesh_at(case_root / f'processor{pieces}') is not None:
        pieces += 1
    whole = _mesh_at(case_root) is not None
    if pieces and whole:
        from foammesh.core.mesh.mesh_preview import pieces_left_over
        if pieces_left_over(case_root):
            return 1        # DP-8685. What a stopped run left is not the mesh.
    return pieces or int(whole)


#: DP-6689. The refusal code of an export asked of a case that holds no
#: mesh. MEASURED on ``t4/saved/snappy/rotor`` (a saved two-region snappy
#: case, never meshed): the OpenFOAM and ``.foammesh`` exports skipped the
#: copy step's "nothing to export" check, which only the one-region branch
#: reaches, ran ``splitMeshRegions`` and failed with an OpenFOAM error.
NO_MESH_TO_EXPORT = 'no_mesh_to_export'

NO_MESH_TO_EXPORT_SENTENCE = (
    'Nothing to export: this case has no mesh yet (no polyMesh was found in '
    'constant/, in a time directory or in a processor directory). Generate '
    'the mesh, then export. Nothing has been exported and no OpenFOAM tool '
    'was started.')


class NoMeshToExportError(RuntimeError):
    """An export asked of a case with no mesh, refused before it starts."""

    code = NO_MESH_TO_EXPORT

    def __init__(self, message: str = NO_MESH_TO_EXPORT_SENTENCE):
        super().__init__(message)


def has_mesh_to_export(case_path) -> bool:
    """Whether the case holds a mesh any export could read (DP-6689)."""
    return _mesh_pieces(case_path) > 0


#: The files a ``polyMesh`` is not a mesh without (``isPolyMesh``'s).
_MESH_FILES = ('points', 'faces', 'owner', 'neighbour', 'boundary')


def incomplete_mesh(case_path) -> list[str]:
    """DP-6717. The files missing from a ``polyMesh`` the case holds in part.

    Read where the copy step reads a mesh: ``constant/polyMesh``, a time
    directory, the processor cases. Paths are relative to the case root,
    e.g. ``constant/polyMesh/points``; ``[]`` when no ``polyMesh`` folder
    holds any mesh file (no mesh at all) or one is whole.
    """
    root = _case_root(case_path)
    folders = [root]
    index = 0
    while (root / f'processor{index}').is_dir():
        folders.append(root / f'processor{index}')
        index += 1
    missing = []
    for folder in folders:
        places = [folder / Directory.CONSTANT_DIRECTORY_NAME]
        try:
            places += sorted((item for item in folder.iterdir()
                              if item.name.isdigit() and item.is_dir()),
                             key=lambda item: int(item.name))
        except OSError:
            pass
        for place in places:
            poly_mesh = place / Directory.POLY_MESH_DIRECTORY_NAME
            present = [name for name in _MESH_FILES
                       if (poly_mesh / name).is_file()
                       or (poly_mesh / f'{name}.gz').is_file()]
            if present and len(present) < len(_MESH_FILES):
                missing += [(poly_mesh / name).relative_to(root).as_posix()
                            for name in _MESH_FILES if name not in present]
    return missing


def no_mesh_to_export_sentence(case_path) -> str:
    """What the ``no_mesh_to_export`` refusal says about this case.

    DP-6717. A case whose mesh is there in part (a ``polyMesh`` with no
    ``points``) is named so: "no mesh yet", or OpenFOAM's error further on,
    hid what is missing.
    """
    missing = incomplete_mesh(case_path)
    if not missing:
        return NO_MESH_TO_EXPORT_SENTENCE
    return ("Nothing to export: the case's mesh is incomplete: "
            + ', '.join(missing) + (' is' if len(missing) == 1 else ' are')
            + ' missing. Generate the mesh again, then export. Nothing has '
            'been exported and no OpenFOAM tool was started.')


def require_mesh_to_export(case_path) -> None:
    """Refuse, before anything is staged or launched, a case with no mesh.

    DP-6717. A case holding a mesh only in part is told which files are
    missing (``no_mesh_to_export_sentence``), under the same code.
    """
    if not has_mesh_to_export(case_path):
        raise NoMeshToExportError(no_mesh_to_export_sentence(case_path))


def _exportLayout(session) -> _ExportLayout:
    """The layout of the run whose mesh is about to be exported.

    Plan 32 UX-13 / DP-229. This was
    ``LocalSettings(session.storage_path).parallelEnvironment()`` alone: the
    per-project Parallel Environment dialog. That store is not what the
    meshing run resolved its ranks from and nothing writes a finished run back
    into it, so it says whatever it was last left saying. MEASURED: with the
    dialog holding two, a serial native mesh failed its first export looking
    for a ``processor0`` directory the run had never created; it exported only
    after the count was hand-edited to one, without remeshing.

    The accepted run records the layout it really used, so that is read first.
    A case meshed before that record existed has none, and then the legacy
    store is read exactly as it was before -- no stored case changes shape and
    no existing case exports differently than it did.

    DP-257. Both of those are records *about* the mesh, and the guided
    workflow writes neither: a stage started from an engine row opens no run
    directory, so ``accepted_run_layout`` answers ``None`` and the dialog is
    read after all. MEASURED on the guided snappy walk -- the journey set two
    cores in the Parallel Environment dialog, the run was serial, and the
    export refused a finished ``constant/polyMesh`` with ``nothing to export
    for processor0``, writing no file and advancing no task. So the last word
    belongs to the mesh: the pieces it is actually written in are counted, and
    a declared count that disagrees is corrected to them. The declared record
    is still what names the run, and a case with no mesh to read keeps it
    whole -- the refusal such a case needs is the copy step's, one call later.
    """
    recorded = None
    try:
        recorded = accepted_run_layout(session.case_path)
    except OSError:
        recorded = None
    if recorded:
        declared = _ExportLayout(
            int(recorded.get('cores') or 1),
            str(recorded.get('run_id') or ''), 'accepted-run')
    else:
        parallel = LocalSettings(session.storage_path).parallelEnvironment()
        declared = _ExportLayout(
            int(parallel.np()) if parallel.isParallelOn() else 1)
    pieces = _mesh_pieces(session.case_path)
    if (pieces > 1 and recorded and not recorded.get('decomposed')
            and _pieces_predate_case_mesh(session.case_path)):
        # DP-6123. MEASURED live 2026-11-01 on the CHT tubes: a serial Gmsh
        # run published `constant/polyMesh` beside the fifteen processor
        # cases a snappy run had left an hour before, the count read fifteen
        # and the export checked the snappy pieces' zones -- "the mesh has no
        # cell zone for pipe_solid" -- over a Gmsh mesh that had all three.
        # Pieces older than the mesh the accepted serial run wrote are an
        # earlier run's.
        return declared
    if pieces and pieces != declared.np():
        return _ExportLayout(pieces, declared.run_id, 'mesh-on-disk')
    return declared


def _rootHoldsTheWholeMesh(case_path) -> bool:
    """DP-9296. Whether the case's own ``constant/polyMesh`` is the mesh its
    processor cases hold, so it is exported as it stands.

    The record written when the pieces were joined (or split off) names the
    case mesh they stand for. It is not believed for another case mesh, for
    pieces written after it, or for a join that has still to be made."""
    from foammesh.core.jobs.run_records import (DECOMPOSITION_RECORD,
                                                PENDING_GATHER)
    from foammesh.core.workflow.task_state_store import mesh_identity
    case_path = Path(case_path)
    case_root = _case_root(case_path)
    record = case_path.joinpath(*DECOMPOSITION_RECORD)
    try:
        identity = json.loads(
            record.read_text(encoding='utf-8'))['root_identity']
        recorded_at = record.stat().st_mtime
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if (not identity or case_path.joinpath(*PENDING_GATHER).exists()
            or identity != mesh_identity(case_root)
            or _mesh_at(case_root)
            != case_root / Directory.CONSTANT_DIRECTORY_NAME):
        return False
    pieces = 0
    while (mesh := _mesh_at(case_root / f'processor{pieces}')) is not None:
        if _mesh_written_at(mesh) > recorded_at:
            return False
        pieces += 1
    return True


def _mesh_written_at(directory) -> float:
    """When the mesh under *directory* (``constant`` or a time) was written."""
    mesh = Path(directory) / Directory.POLY_MESH_DIRECTORY_NAME
    times = [(mesh / name).stat().st_mtime for name in ('owner', 'faces')
             if (mesh / name).is_file()]
    return max(times) if times else 0.0


def _pieces_predate_case_mesh(case_path) -> bool:
    """Whether the processor cases were written before the case's own mesh."""
    case_root = _case_root(case_path)
    serial = _mesh_at(case_root)
    first = _mesh_at(case_root / 'processor0')
    if serial is None or first is None:
        return False
    return _mesh_written_at(first) < _mesh_written_at(serial)


#: Every export event this module and its siblings write is recorded under
#: ``export:<entry_id>``; ``history.query`` hands them back under
#: ``artifacts``.
EXPORT_EVENT_PREFIX = 'export:'
#: The mesh handed over inside the project file.
PROJECT_FILE_EVENT = 'export:foammesh'


def _storedCheckStop(case_path) -> list:
    """DP-8911. How the Quality step's checkMesh ended if not well."""
    from foammesh.core.quality.checkmesh_service import MeshCheckService
    try:
        report = MeshCheckService.load_report(case_path)
    except (OSError, ValueError):
        return []
    if report is None or report.stale or not report.result.stopped:
        return []
    return [report.result.to_dict()['level_line']]


def _storedExtraCheckWarnings(case_path) -> list:
    """DP-6678. See ``foammesh_records.stored_extra_check_warnings``; a
    report that cannot be read lists nothing and never stops an export."""
    from foammesh.core.import_export import foammesh_records as records
    try:
        return records.stored_extra_check_warnings(case_path)
    except Exception:                                       # noqa: BLE001
        import logging
        logging.getLogger(__name__).debug(
            'the stored checkMesh report was not read', exc_info=True)
        return []


def _dropPieces(case_root) -> None:
    """DP-7074. Remove the processor cases and the dictionary that was
    written only to join them from an exported case that now holds the
    joined mesh."""
    case_root = Path(case_root)
    for path in sorted(case_root.glob('processor*')):
        if path.is_dir():
            rmtree(path)
    (case_root / 'system' / 'decomposeParDict').unlink(missing_ok=True)


def _dropCellMap(case_root) -> None:
    """Remove the map of which processor held each cell (``cellProc``, which
    reconstructPar writes beside the mesh it joins; MEASURED on ERE-5) from
    an exported case. DP-9013: also from one that was copied from the joined
    mesh of the case, which has the map of its run."""
    constant = Path(case_root) / Directory.CONSTANT_DIRECTORY_NAME
    for mesh in (constant / Directory.POLY_MESH_DIRECTORY_NAME,
                 *constant.glob('*/' + Directory.POLY_MESH_DIRECTORY_NAME)):
        for name in ('cellProc', 'cellProc.gz'):
            (mesh / name).unlink(missing_ok=True)


def _meshLayout(parallel, db) -> dict:
    """DP-7074. What the hand-off says about the run's layout: the cores
    it meshed on and how it split them, as information. ``decomposed`` is
    about the exported content, which is always the joined mesh."""
    method = None
    if parallel.isParallelOn():
        try:
            method = decomposition.DecompositionSettings.read(db).method
        except Exception:                                   # noqa: BLE001
            method = None
    return {'decomposed': False,
            'meshedOnCores': parallel.np(),
            'decompositionMethod': str(method) if method else None}


def export_layout_details(source: str, run_id: str, cores, decomposed=None
                          ) -> dict:
    """The four details every export files about the layout it reproduced.

    DP-229 gave the authored OpenFOAM step these four keys; the native SU2
    copy in ``core/import_export/service.py`` filed a run id under a second
    spelling and nothing else, so half the exports a case can make carried
    three fewer facts than the other half and the reader had to know two
    vocabularies. One helper, called by both writers, is what keeps a single
    history speaking one language.
    """
    count = max(1, int(cores or 1))
    return {'mesh_layout_source': str(source or ''),
            'mesh_layout_run_id': str(run_id or ''),
            'decomposed': bool(count > 1 if decomposed is None else decomposed),
            'cores': count,
            # DP-7074. The run's cores, under a name that cannot be read as
            # the export's: an OpenFOAM export is the joined mesh.
            'meshed_on_cores': count}


def export_record(entries, *, project_file: bool = False) -> dict:
    """What the last export of this case wrote, and which run it came from.

    DP-244. The record has existed since DP-229 -- destination, the accepted
    run the layout was reproduced from, whether it was decomposed and over how
    many cores -- and nothing read it back, so the one surface that exists to
    say an export happened said only what it said before one.

    *entries* is the ``artifacts`` list of a ``history.query`` payload, or any
    iterable of the same mappings. The reader is pure and takes no session: it
    is called from the view, from the CLI and from tests, and a reader that
    needed a case open could not be any of those.

    Two spellings of one thing are accepted on purpose. The authored OpenFOAM
    step records ``mesh_layout_run_id``; ``_copy_native_su2`` records the same
    identifier as ``run_id``. A reader that knew only one spelling would tell
    an SU2 user that no run was recorded.

    DP-7600. The mesh handed over inside the project file is not where the
    mesh was exported to: it is written after every export, and the page named
    the .foammesh for a folder the person had just chosen. *project_file*
    takes it in too.
    """
    latest = None
    for entry in entries or ():
        if not isinstance(entry, dict):
            continue
        operation = str(entry.get('operation') or '')
        if not operation.startswith(EXPORT_EVENT_PREFIX):
            continue
        if operation == PROJECT_FILE_EVENT and not project_file:
            continue
        # A refused export is not where the mesh went.
        if str(entry.get('status') or 'applied') not in ('applied', 'ok'):
            continue
        latest = entry
    if latest is None:
        return {}
    details = dict(latest.get('details') or {})
    return {
        'entry_id': str(latest.get('operation'))[len(EXPORT_EVENT_PREFIX):],
        'mesh_mark': str(details.get('mesh_mark') or ''),
        'destination': str(details.get('destination') or ''),
        'run_id': str(details.get('mesh_layout_run_id')
                      or details.get('run_id') or ''),
        'layout_source': str(details.get('mesh_layout_source')
                             or details.get('source') or ''),
        'decomposed': bool(details.get('decomposed')),
        'cores': int(details.get('cores') or 1),
        'total_bytes': int(details.get('total_bytes') or 0),
        'case': str(details.get('case') or ''),
        'timestamp': str(latest.get('timestamp') or ''),
        'history_entry_id': str(latest.get('entry_id') or ''),
        # DP-6678. What that export said of its non-conformal couples: a
        # sentence for each that joined with low coverage.
        'notes': [str(note) for note in details.get('notes') or ()],
    }


def export_of_an_earlier_mesh(record, case_path) -> bool:
    """DP-9410. Whether the case's mesh is another one than the one the
    record's export wrote. ``False`` when either cannot be told."""
    written = str((record or {}).get('mesh_mark') or '')
    if not written or case_path is None:
        return False
    now = mesh_content_mark(case_path)
    return bool(now) and now != written


def export_destination_missing(record) -> bool:
    """Whether the destination the record names is no longer on disk.

    DP-244 left this standing: the record names the destination that was
    written and not whether it is still there, so a folder moved, renamed or
    deleted after an export still read as exported. This asks the second
    question without touching the first -- the history entry stays the record
    of an act, and the answer here is about the disk today.

    ``False`` when there is nothing to check and when the filesystem refuses
    to answer: a record with no destination makes no claim, and a share that
    is offline is not a destination that was thrown away.
    """
    destination = str((record or {}).get('destination') or '').strip()
    if not destination:
        return False
    try:
        return not Path(destination).exists()
    except OSError:
        return False


def _checkCancelled(session, job=None) -> None:
    """DP-7747. End the export when Cancel was pressed.

    The programs of an export were stopped by Cancel; the work between them
    was not known to it, so it answered that nothing was running, or the
    export went on after the program it had stopped.

    DP-8458. *job* is the program that has just ended: one stopped by itself
    was told as a program that failed.
    """
    if job is not None:
        pipeline_cancel.program_stopped(job, session.case_path)
        if job.status is JobStatus.CANCELLED:
            raise pipeline_cancel.PipelineCancelled('the export was cancelled')
    token = pipeline_cancel.current(session.case_path)
    if token is not None:
        token.check()


class AuthoredExportService:
    OUTPUT_TIME = 4

    def __init__(self, *, capabilities=None):
        self._capabilities = capabilities

    async def _run(self, session, utility, arguments=(), *, cwd,
                   parallel=None, on_line=None):
        if self._capabilities is None:
            raise RuntimeError(
                'authored export requires the qualified OpenFOAM runtime')
        if parallel is not None and parallel.isParallelOn():
            launch = self._capabilities.command(
                'mpirun',
                ('-np', str(parallel.np()), utility, '-parallel', *arguments),
                cwd=cwd)
        else:
            launch = self._capabilities.command(
                utility, arguments, cwd=cwd)
        _checkCancelled(session)
        run = pipeline_cancel.current(session.case_path)
        log_path = session.storage_path / 'logs' / f'authored-export-{utility}.log'
        job = await session.jobs.run(JobRequest(
            name=f'authored export: {utility}', argv=launch.argv, cwd=cwd,
            mutation=True, log_path=log_path,
            cleanup_argv=launch.cleanup_argv,
            **({} if run is None else {'cancelled': lambda: run.cancelled})),
            on_line=on_line)
        _checkCancelled(session, job)
        if job.status is not JobStatus.DONE:
            # DP-540 (MA24-02). MEASURED on S6: the modal said only "process
            # exited with code 1" while the log held OpenFOAM's one sentence
            # saying what was wrong. The cause is read out of the log the way
            # a failed meshing stage's is (DP-506), and the log is named.
            cause, _details = read_failure_cause(log_path)
            message = (f'{utility} failed during authored export: '
                       f'{job.error or job.status.value}')
            if cause and cause not in message:
                message += f'\nOpenFOAM: {cause}'
            if log_path.is_file():
                message += f'\nLog: {log_path}'
            raise RuntimeError(message)

    async def _requireRegionZones(self, session, file_system, regions,
                                  parallel, on_line=None, *, inner=(),
                                  bodies=None):
        """Cell zones for the region split, or a refusal that says why.

        DP-538/DP-539 (MA24-02). Returns what was written for the split from
        the region points -- the caller removes each with
        ``_removeRegionZoneFile`` afterwards -- or nothing when the mesh's own
        zones already cover it.

        DP-5749. A decomposed mesh was returned unzoned, and the parallel
        split died on "Cell 0 ... is not in a cellZone" (MEASURED: the 15-core
        CHT tube). Its pieces cross processors, so OpenFOAM makes the zones:
        ``topoSet -parallel``, ``regionToCell`` from each region point.

        DP-6058. A Gmsh region is a typed solid whose zone the mesher wrote
        under its name: nothing is made, and a mesh whose zones are not the
        regions is refused, saying which.

        DP-6678. *inner* names the cell zones that lie inside a region, each
        with the regions it may lie in (DP-7809); they are no region, and
        ``_nestZoneBodies`` counts them with theirs.
        """
        if are_solids(regions):
            names = [region.value('name') for region in regions.values()]
            sources = ([self._meshSourcePath(file_system, index)
                        for index in range(parallel.np())]
                       if parallel.isParallelOn()
                       else [self._meshSourcePath(file_system)])
            def require():
                for source in sources:
                    if source is not None:
                        require_solid_zones(
                            source / Directory.POLY_MESH_DIRECTORY_NAME, names,
                            inner=inner)
            try:
                await _offTheLoop(require)
            except RegionZoneError as error:
                raise RuntimeError(
                    f'the mesh cannot be split into its regions: {error}'
                ) from error
            # DP-6717. A zone Gmsh published as ``<region>_<8 hex>`` is
            # split under the region's own name; the mesher's file is put
            # back after the split (``_removeRegionZoneFile``).
            written = []

            def name():
                for source in sources:
                    if source is not None:
                        made = name_solid_zones(
                            source / Directory.POLY_MESH_DIRECTORY_NAME, names,
                            inner=inner)
                        if made is not None:
                            written.append(made)
            try:
                await _offTheLoop(name)
            except BaseException:
                _removeRegionZoneFiles(written)
                raise
            return written
        if inner:
            return await self._zonesAroundInner(
                session, self._sourceMeshes(file_system, parallel), regions,
                inner, bodies)
        if parallel.isParallelOn():
            return await self._requireDecomposedRegionZones(
                session, file_system, regions, parallel, on_line)
        source = self._meshSourcePath(file_system)
        if source is None:
            return []
        # Lazy: the points are read only when the mesh has no zones.
        # DP-7740. They are typed where the geometry is; the mesh may have
        # been scaled, moved or turned since.
        frame = transform_record.load(session.case_path)
        seeds = ((region.value('name'), transform_record.moved_point(
            frame, region.vector('point'))) for region in regions.values())
        try:
            written = await _offTheLoop(
                prepare_region_zones,
                source / Directory.POLY_MESH_DIRECTORY_NAME, seeds,
                undo=lambda made: _removeRegionZoneFiles(
                    [] if made is None else [made]))
        except RegionZoneError as error:
            raise RuntimeError(
                f'the mesh cannot be split into its regions: {error}') from error
        return [] if written is None else [written]

    @staticmethod
    async def _zonesAroundInner(session, meshes, regions, inner,
                                bodies) -> list:
        """DP-7809. The regions' zones of a mesh with zones inside them."""
        frame = transform_record.load(session.case_path)       # DP-7740
        seeds = [(region.value('name'), transform_record.moved_point(
            frame, region.vector('point'))) for region in regions.values()]
        written = []

        def write():
            for mesh, zones in zip(meshes, zones_by_region(
                    meshes, seeds, inner, bodies) or ()):
                written.append(zones_for_the_split(mesh, zones))
        try:
            await _offTheLoop(write)
        except RegionZoneError as error:
            raise RuntimeError(
                f'the mesh cannot be split into its regions: {error}') from error
        except BaseException:
            _removeRegionZoneFiles(written)
            raise
        return written

    async def _requireDecomposedRegionZones(self, session, file_system,
                                            regions, parallel, on_line):
        meshes = []
        for index in range(parallel.np()):
            source = self._meshSourcePath(file_system, index)
            if source is None:
                return []
            meshes.append(source / Directory.POLY_MESH_DIRECTORY_NAME)
        frame = transform_record.load(session.case_path)       # DP-7740
        seeds = [(region.value('name'), transform_record.moved_point(
            frame, region.vector('point'))) for region in regions.values()]
        try:
            # DP-5751. A mesher's zones are completed and named by region,
            # as the serial export does (``complete_region_zones``).
            plan = await _offTheLoop(decomposed_region_plan, meshes, seeds)
        except RegionZoneError as error:
            raise RuntimeError(
                f'the mesh cannot be split into its regions: {error}') from error
        if plan is None:
            return []
        case_root = file_system.caseRoot()
        dictionary = case_root / 'system' / REGION_ZONES_DICT
        written = [dictionary]
        # DP-6678. The sets the mesher left beside its mesh stay there.
        sets_before = {}
        try:
            dictionary.write_text(region_zones_dict(*plan), encoding='ascii',
                                  newline='\n')
            for mesh in meshes:
                set_zones_aside(mesh)
                written.append(mesh / CELL_ZONES)
                sets_before[mesh / 'sets'] = _setNames(mesh / 'sets')
            await self._run(
                session, 'topoSet',
                ('-dict', f'system/{REGION_ZONES_DICT}'),
                cwd=case_root, parallel=parallel, on_line=on_line)
        except BaseException:
            _removeRegionZoneFiles([*written, *_setsMadeSince(sets_before)])
            raise
        return [*written, *_setsMadeSince(sets_before)]

    def _nestZoneBodies(self, file_system, parallel, written, nested):
        """How to split a mesh that holds a cell zone inside a region.

        DP-6678 (a rotating or a porous body inside the fluid of a case of
        several regions). ``splitMeshRegions -cellZonesOnly`` splits by the
        mesh's own ``cellZones``, where the body's zone would be cut out as
        a region of its own. So the zones to split by -- the regions, each
        with the cells of the zones inside it -- are written beside
        ``cellZones`` (``nest_zones``) and the split reads that file
        (``-cellZonesFileOnly``), while ``cellZones`` is the mesher's own
        again: OpenFOAM then carries the body's cell zone, and the face zone
        around it, into its region. MEASURED on OpenFOAM 13
        (``plans/evidence/dp6678/zones/nested_tools_probe.txt``).

        *written* is what ``_requireRegionZones`` returned and is kept up to
        date, so the caller's clean-up removes what stands. Returns the
        arguments of the split.
        """
        for poly_mesh in self._sourceMeshes(file_system, parallel):
            try:
                written.append(nest_zones(poly_mesh, nested))
            except RegionZoneError as error:
                raise RuntimeError(
                    f'the mesh cannot be split into its regions: {error}'
                ) from error
            made = poly_mesh / CELL_ZONES
            if made in written:
                # The zones made for the split are in the file now; the
                # mesher's own are put back, to be carried into the regions.
                written.remove(made)
                restore_cell_zones(made)
        return ('-cellZonesFileOnly', SPLIT_CELL_ZONES)

    def _requireReachableDestination(self, destination, utilities):
        """Refuse a destination no utility can be pointed at, up front.

        Plan 33 W-P. MEASURED on the live campaign, leg `1/3 snappy elbow
        auto for openfoam` at four cores: the export moved all four processor
        meshes into the destination, wrote `decomposeParDict`, and only then
        asked the runtime to run `reconstructPar` there -- which refused,
        because the destination was relative and the WSL profile cannot
        translate such a path. What the reader was left with was a
        destination holding four processor cases and no mesh, a source case
        with its mesh copied out, and a sentence saying the export failed.

        The translation is attempted here, before anything is staged, moved
        or created, for exactly the utilities this export will launch into
        the destination. Building a command launches nothing; it is the same
        call `_run` makes, so a destination that passes here is one the
        runtime can be pointed at later.
        """
        if self._capabilities is None or not utilities:
            return
        case_root = Path(destination)
        for utility in utilities:
            try:
                self._capabilities.command(utility, (), cwd=case_root)
            except LaunchProfileError as error:
                raise RuntimeError(
                    f'the OpenFOAM runtime cannot be pointed at this export '
                    f'destination, so nothing has been exported and the mesh '
                    f'is untouched: {error}') from error

    def _meshSourcePath(self, file_system, processorNo=None):
        """The directory that actually holds the finished mesh.

        snappyHexMesh used to leave the mesh behind as numbered time
        directories, and the export copied the last of those into
        ``OUTPUT_TIME``. Both engines now publish to ``constant/polyMesh``
        instead. Prefer a numbered directory when one still holds a mesh so
        that a case meshed by an older build keeps exporting, and fall back to
        ``constant``.
        """
        root = (file_system.caseRoot() if processorNo is None
                else file_system.processorPath(processorNo, False))
        return _mesh_at(root, self.OUTPUT_TIME)

    def _sourceMeshes(self, file_system, parallel) -> list[Path]:
        """The ``polyMesh`` of the finished mesh, or of each piece of it."""
        sources = ([self._meshSourcePath(file_system, index)
                    for index in range(parallel.np())]
                   if parallel.isParallelOn()
                   else [self._meshSourcePath(file_system)])
        return [source / Directory.POLY_MESH_DIRECTORY_NAME
                for source in sources if source is not None]

    def _sourceFingerprint(self, file_system) -> str:
        """DP-7225. The fingerprint of the serial mesh the export copies,
        or ``''`` when it cannot be read."""
        from foammesh.core.case.model import fingerprint_poly_mesh
        source = self._meshSourcePath(file_system)
        if source is None:
            return ''
        try:
            return fingerprint_poly_mesh(
                source / Directory.POLY_MESH_DIRECTORY_NAME).digest
        except (OSError, ValueError):
            return ''

    async def _stageMesh(self, file_system, parallel):
        """Copy the finished mesh into ``OUTPUT_TIME`` for the export steps.

        Everything downstream moves ``<case>/<OUTPUT_TIME>/polyMesh`` into the
        destination, so the mesh has to be there whichever of the two layouts
        it was written in.
        """
        indices = range(parallel.np()) if parallel.isParallelOn() else (None,)
        for index in indices:
            source = self._meshSourcePath(file_system, index)
            if source is None:
                where = '' if index is None else f' for processor{index}'
                raise RuntimeError(
                    f'nothing to export{where}: no mesh was found in a time '
                    f'directory or in constant/polyMesh')

            destination = file_system.timePath(self.OUTPUT_TIME, index)
            if destination.exists():
                rmtree(destination)
            await asyncio.to_thread(
                shutil.copytree,
                source / Directory.POLY_MESH_DIRECTORY_NAME,
                destination / Directory.POLY_MESH_DIRECTORY_NAME)

    def _dropStagedMesh(self, file_system, parallel) -> None:
        """DP-7806. Remove the copy ``_stageMesh`` made: a failed export left
        a second mesh in the case, in a time directory of its own."""
        for index in (range(parallel.np()) if parallel.isParallelOn()
                      else (None,)):
            try:
                rmtree(file_system.timePath(self.OUTPUT_TIME, index))
            except OSError:
                pass            # what the export failed over is said instead

    def _regionMeshRoot(self, file_system, regions, index=None):
        """Where splitMeshRegions left the per-region meshes.

        It writes to ``constant`` when the mesh it read was there and to the
        latest time directory otherwise, so neither location can be assumed.
        DP-5752. A parallel split writes them in each processor directory,
        which ``index`` names.
        """
        probe = next(iter(regions.values())).value('name')
        if index is None:
            candidates = [file_system.constantPath()]
        else:
            candidates = [file_system.processorPath(index, False)
                          / Directory.CONSTANT_DIRECTORY_NAME]
        candidates += [file_system.timePath(time, index)
                       for time in range(self.OUTPUT_TIME, -1, -1)]
        for candidate in candidates:
            if isPolyMesh(candidate / probe / Directory.POLY_MESH_DIRECTORY_NAME):
                return candidate

        where = '' if index is None else f' for processor{index}'
        # DP-6717. Say what the split did write, so a region mesh under
        # another name than the region's is not read as no mesh at all.
        found = sorted({
            item.name for candidate in candidates if candidate.is_dir()
            for item in candidate.iterdir()
            if isPolyMesh(item / Directory.POLY_MESH_DIRECTORY_NAME)})
        names = names_text(str(region.value('name'))
                          for region in regions.values())
        raise RuntimeError(
            f'nothing to export{where}: OpenFOAM made no mesh '
            f'for the region {probe} (the regions: {names}); '
            + (f'it wrote region meshes named {names_text(found)}, which are '
               f'not the regions. Mesh the case again so its cell zones are '
               f'named as its regions'
               if found else 'it wrote no region mesh at all'))

    async def _createCellZones(self, session, file_system, exported, zones,
                               surfaces, regions, progress, on_line, *,
                               keep=()):
        """Add the cell-zone volumes to the mesh the export has just placed.

        DP-553/DP-554 (0924 follow-up: OpenFOAM 13 topoSet has no
        cellZoneSet). The export used to write a ``topoSetDict`` into the
        meshing case and run ``topoSet`` there, after staging the mesh into
        ``<case>/4/polyMesh``. That case starts at time 0, so OpenFOAM read
        and zoned ``constant/polyMesh`` -- MEASURED on OpenFOAM 13: a cube
        staged into ``4/`` came out of ``topoSet`` with ``boxZone``,
        ``ballZone`` and ``pipeZone`` in ``constant/polyMesh/cellZones`` and
        no ``cellZones`` in ``4/polyMesh``, the mesh that is exported. And
        ``topoSet`` is deprecated in v13 in favour of ``createZones``.

        So the zones are made here, by ``createZones``, in the exported case
        and after the mesh is in its ``constant`` (reconstructed, when the run
        was decomposed), which is the only mesh that time 0 there can mean.
        A region case runs it once per region with ``-region``, reading
        ``system/<region>/createZonesDict``.

        DP-6678. *keep* names the regions that hold a cell zone of their
        own (a rotating or a porous body inside the region): their
        ``cellZones`` is that zone and is not removed.
        """
        if not zones.isBuilt():
            return

        for name in surfaces:
            shutil.copyfile(
                file_system.triSurfacePath() / surfaceFileName(name),
                exported.triSurfacePath() / surfaceFileName(name))

        progress('Processing Cell Zones')
        # DP-7740. The volumes are typed where the geometry is: the cells
        # are picked with the mesh there, and the mesh is moved back.
        frame = transform_record.load(session.case_path)
        if len(regions) == 1:
            zones.write()
            with placement.in_geometry_frame(
                    (exported.polyMeshPath() for _one in (0,)), frame):
                await self._run(
                    session, 'createZones', cwd=exported.caseRoot(),
                    on_line=on_line)
            return
        for region in regions.values():
            name = region.value('name')
            if not zones.generatesZones():
                # DP-563 (0924 rerun). ``splitMeshRegions -cellZonesOnly``
                # hands every region every split zone -- its own whole, the
                # others empty -- and those are all the zones a split region
                # holds, since the split is by exactly those zones. With no
                # volume to add, removing them leaves an empty list, and
                # ``createZones`` does not write an empty list, so the file
                # the split left would stand. MEASURED on S6: both
                # ``cube_a_fluid`` and ``cube_b_fluid`` carried both zones.
                # The file is removed instead; a region needs no zone that is
                # the whole of itself.
                if name in keep:
                    continue
                for stale in ('cellZones', 'cellZones.gz'):
                    (exported.polyMeshPath(name) / stale).unlink(
                        missing_ok=True)
                continue
            await exported.createRegionSystemDirectory(name)
            zones.setRegion(name).write()
            with placement.in_geometry_frame(
                    (exported.polyMeshPath(name) for _one in (0,)), frame):
                await self._run(
                    session, 'createZones', ('-region', name),
                    cwd=exported.caseRoot(), on_line=on_line)

    async def _convertToAscii(self, session, exported, regions, progress,
                              on_line, parallel=None):
        """Rewrite a binary exported mesh as ASCII; nothing when it is ASCII.

        Plan 50 IP15 (DP-6424). The working case may be written ``binary``
        (``openfoam/working_format.py``), and every export step above moves
        its files into the destination as they are. FoamFlow and every case
        exported so far read ASCII, so a binary mesh is converted here, in
        the destination, by OpenFOAM's own ``foamFormatConvert`` -- the
        destination's ``controlDict`` names no ``writeFormat``, so it writes
        ASCII, OpenFOAM's default -- and never copied as it is. An ASCII
        mesh launches nothing: its export is the copy it always was.

        What ``foamFormatConvert`` does not rewrite is finished here:
        ``boundary`` is text already and keeps only its header's
        ``format binary`` word, and a plain ``labelList`` the utility leaves
        (``cellLevel``, ``pointLevel``) is written out the way OpenFOAM writes
        one in ASCII. Anything still binary after that refuses the export by
        name -- before the hand-off manifest checksums it.

        DP-7074. A parallel export holds the joined mesh only, so there are
        no processor cases left to convert; any found are converted too, by
        the same utility run ``-parallel``.
        """
        from foammesh.openfoam.working_format import binary_meshes
        case_root = Path(exported.caseRoot())
        constant = Path(exported.constantPath())
        processors = [path / Directory.CONSTANT_DIRECTORY_NAME
                      for path in sorted(case_root.glob('processor*'))
                      if path.is_dir()]
        serial, pieces = await _offTheLoop(lambda: (             # DP-8756
            bool(binary_meshes(constant)),
            any(binary_meshes(path) for path in processors)))
        if not serial and not pieces:
            return
        progress('Converting the mesh to ASCII')
        arguments = ('-allRegions',) if len(regions) > 1 else ()
        if serial:
            await self._run(session, 'foamFormatConvert', arguments,
                            cwd=case_root, on_line=on_line)
        if pieces and parallel is not None and parallel.isParallelOn():
            await self._run(session, 'foamFormatConvert', arguments,
                            cwd=case_root, parallel=parallel,
                            on_line=on_line)
        left = await _offTheLoop(lambda: [
            path for root in (constant, *processors)
            for path in ascii_fixups(root)])
        if left:
            names = names_text(
                str(path.relative_to(Path(exported.caseRoot())))
                for path in left)
            raise RuntimeError(
                f'foamFormatConvert ran but the exported mesh is still binary '
                f'in {names}; the export is refused rather than written in a '
                'format FoamFlow and the earlier exports do not use.')

    @staticmethod
    def _zonesOfTheMesher(exported, regions, zones, splits,
                          nested) -> list:
        """The drawn cell zones ``createZones`` must not make here.

        DP-7801. ``createZones`` picks the cells whose centre is inside the
        drawn shape, and a zone made again replaces the one of the mesh. It
        stood in for a sliding zone the mesh did not hold: the interface was
        then cut along a staircase of cells. A sliding zone is therefore the
        mesh's own or refused (``zone_split.settle``), and a zone the mesh
        holds keeps the cells its faces were cut around. In a case of
        several regions that is a zone of *nested*, kept inside its region;
        any other is lost when the mesh is split and is made again, as before.
        DP-8224. A porous body drawn in one of two regions was made again
        though its zone was kept, with 65 cells for the 64 in its faces.
        """
        found = {item.cell_zone for item in splits if item.split}
        drawn = zones.names()
        if not drawn:
            return sorted(found)
        for region, poly_mesh in _exportedPolyMeshes(exported, regions).items():
            held = zone_split.held_cell_zones(poly_mesh)
            for name in drawn:
                zone = zone_split.resolve_cell_zone(name, held)
                if zone and (len(regions) < 2
                             or region in (nested.get(name),
                                           nested.get(zone))):
                    found.add(name)
        return sorted(found)

    async def _splitZoneInterfaces(self, session, exported, splits,
                                   progress, on_line):
        """Make the cell-zone interfaces in the exported mesh (DP-6678).

        ``zone_split.py``: the splits are held against the mesh that is in
        the destination (the cell zone as it was published, the patch names
        free), then OpenFOAM's own utilities make them -- ``createZones``
        for the face zone around the cell zone, ``createBaffles`` and
        ``splitBaffles`` for the pair of patches of a non-conformal one.
        Returns the settled splits; the caller couples and verifies them.
        """
        if not splits:
            return []
        case_root = Path(exported.caseRoot())
        splits = zone_split.settle(
            splits, self._zoneMeshes(exported, splits))
        # A case of several regions: each region's steps run with -region.
        steps = zone_split.region_steps(splits)
        if steps:
            progress('Making the cell zone interfaces')
        for utility, arguments, relative, text in steps:
            if relative:
                path = case_root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding='ascii', newline=chr(10))
            await self._run(
                session, utility, (*arguments, '-case', str(case_root)),
                cwd=case_root, on_line=on_line)
        return splits

    async def _splitJumpSurfaces(self, session, exported, regions, splits,
                                 progress, on_line):
        """Make the pair of patches of each jump surface (DP-6678, R19).

        ``jump_surfaces.py``: a fan or a porous sheet is meshed as internal
        faces with a face zone. Each is found in the exported mesh (which
        region holds its faces, the patch names free), then
        ``createBaffles`` splits it into ``<name>_0`` and ``<name>_1``: a
        ``cyclic`` pair, or two plain patches (parted by ``splitBaffles``)
        that the one ``createNonConformalCouples`` run couples. Returns the
        settled splits; the caller couples and verifies them.
        """
        if not splits:
            return []
        case_root = Path(exported.caseRoot())
        splits = jump_surfaces.settle(
            splits, _exportedPolyMeshes(exported, regions))
        steps = jump_surfaces.steps(splits)
        if steps:
            progress('Making the jump surfaces')
        for utility, arguments, relative, text in steps:
            if relative:
                path = case_root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding='ascii', newline=chr(10))
            await self._run(
                session, utility, (*arguments, '-case', str(case_root)),
                cwd=case_root, on_line=on_line)
        return splits

    @staticmethod
    def _zoneMeshes(exported, splits) -> dict:
        """``{region: polyMesh}`` of the meshes the splits lie in."""
        return {region: (exported.polyMeshPath(region) if region
                         else exported.polyMeshPath())
                for region in zone_split.regions_of(splits)}

    def _keepZoneBodies(self, exported, regions, nested) -> tuple:
        """Leave each region the cell zones that lie inside it.

        DP-6678. After a split that carried the mesh's own zones along,
        every region holds every one of them -- the body's zone in its
        region, the regions' own zones whole or empty. A region keeps the
        zones of the bodies inside it and nothing else. Returns the regions
        that keep one.
        """
        kept = []
        for region in regions.values():
            name = region.value('name')
            own = [zone for zone, parent in nested.items() if parent == name]
            if keep_cell_zones(exported.polyMeshPath(name), own):
                kept.append(name)
        return tuple(kept)

    async def _coupleAfterSplit(self, session, exported, regions,
                                couplings, progress, on_line, *,
                                extra_entries=(), labels=None):
        """Couple the recorded region interfaces and periodic pairs.

        Plan 49 SR4 (DP-5761, DP-5762, DP-5791). After the split, with the
        dictionary form of ``createNonConformalCouples`` that names each
        side's region; see ``couplings.py``. The coupled patches are checked
        on disk, so a coupling that did not happen is said, not exported.

        DP-6678. The patches being there does not say the two sides met:
        the utility makes them for a pair whose transform is wrong and
        joins nothing. What it reports for each couple of the dictionary --
        the recorded ones and *extra_entries* alike -- is read from its own
        output; a couple that joined no face refuses the export, with the
        code ``coupling_joined_nothing``. Returns each couple's coverage
        (``couplings.coverage_summary``). *labels* names the couples of
        *extra_entries* in a sentence (``{entry name: words}``).
        """
        meshes = _exportedMeshes(exported, regions)
        try:
            renames, entries = couplings_module.plan(couplings, meshes)
        except couplings_module.CouplingRefusal as refusal:
            raise RuntimeError(str(refusal)) from refusal
        # DP-6678. The couples of the cell-zone interfaces, made by
        # ``zone_split``, are written into the same dictionary: the utility
        # runs once. Their patches are checked by ``zone_split.verify``.
        entries = [*entries, *extra_entries]
        if not entries:
            return []
        for region, old, new in renames:
            couplings_module.rename_patch(meshes[region], old, new)
        couplings_module.write(exported.caseRoot(), entries)
        progress('Coupling interfaces')
        await self._run(
            session, 'createNonConformalCouples',
            ('-case', str(exported.caseRoot())),
            cwd=exported.caseRoot(), on_line=on_line)
        coupled = couplings_module.coupled_patch_types(meshes)
        made = [name for found in coupled.values() for name in found]
        missing = [str(item.get('name')) for item in couplings
                   if not any(str(item.get('name') or '') and
                              name.startswith(str(item.get('name')) + '_on_')
                              for name in made)]
        if missing:
            raise RuntimeError(
                'OpenFOAM joined the interfaces but the exported mesh holds no '
                f'coupled patch for {names_text(missing)}; nothing coupled '
                'them, so the case is not exported as if it did.')
        labels = {**couplings_module.default_labels(couplings),
                  **dict(labels or {})}
        reported = self._reportedCoverage(session)
        for record in reported:
            if couplings_module.joined_nothing(record):
                raise zone_split.ZoneSplitRefusal(
                    couplings_module.JOINED_NOTHING,
                    couplings_module.refusal_text(record, labels))
        return [summary for summary in (
            couplings_module.coverage_summary(record, labels)
            if record.get('reported') else
            {'name': str(record.get('name') or ''), 'reported': False,
             'note': couplings_module.coverage_note(record, labels)}
            for record in reported) if summary]

    @staticmethod
    def _reportedCoverage(session) -> list:
        """DP-6678. What the last ``createNonConformalCouples`` printed
        for each couple; nothing when its output cannot be read."""
        try:
            log_path = (session.storage_path / 'logs'
                        / 'authored-export-createNonConformalCouples.log')
            text = Path(log_path).read_text(encoding='utf-8',
                                            errors='replace')
        except (OSError, TypeError, AttributeError):
            return []
        return couplings_module.read_coverage(text)

    async def run(self, session, destination: str | Path, *, boundaries=(),
                  options=None, on_line=None, on_progress=None) -> dict:
        destination = Path(destination)
        token = pipeline_cancel.start(session.case_path)     # DP-7747
        try:
            written = await self._writeCase(
                session, destination, boundaries=boundaries, options=options,
                on_line=on_line, on_progress=on_progress)
        finally:
            pipeline_cancel.finish(token)
        handoff = written.handoff
        notes = [*written.missing_zones,
                 *_coverageNotes(written.coverage), *spoken_notes(handoff)]
        entry = record_export_event(
            session.case_path, entry_id='openfoam', destination=destination,
            total_bytes=path_bytes(destination), warnings=notes,
            details={'entry_point': 'authored_export_step',
                     'two_dimensional': options is not None,
                     # DP-229. Which run's layout this export was built
                     # against, so a written case can be traced to the result
                     # it came from rather than to a setting nobody recorded.
                     # Through the shared helper, because the SU2 copy files
                     # the same four facts and two spellings of one record is
                     # what left the reader guessing.
                     **written.layout,
                     # DP-6678. What each non-conformal couple joined.
                     'coupling_coverage': list(written.coverage),
                     'notes': notes,
                     'handoff': handoff})
        return {'destination': str(destination), 'history_entry_id': entry.entry_id,
                'total_bytes': path_bytes(destination),
                'two_dimensional': options is not None,
                'coupling_coverage': list(written.coverage),
                'notes': notes,
                # Plan 49 SR6: the sidecar beside the mesh, and its verdict.
                'handoff': handoff}

    async def run_foammesh(self, session, destination: str | Path, *,
                           boundaries=(), options=None, on_line=None,
                           on_progress=None, deliver=None) -> dict:
        """Write the mesh as one encrypted ``.foammesh`` at *destination*.

        *deliver* (DP-7036) is called with the written file, off the GUI
        thread, and keeps it in the project file; it answers ``{path, ...}``,
        and that path is what the history and the answer name.

        ``plans/FOAMCAD_HANDOFF_2_FOAMMESH_SIDE.md`` R16. The same authored
        export as :meth:`run`, written into a folder beside the destination
        that exists only while this runs, then packed into the one file with
        the version 2 manifest. The folder is removed whatever happens; when
        the final check fails, or anything else does, no file is left at the
        destination and nothing is recorded as exported.

        Measuring and packing a mesh of any size takes as long as the mesh
        is large, so they run in a worker thread. The project is read once
        here, on the thread that owns it, and the thread is given that
        reading (``handoff.snapshot_project``).
        """
        from foammesh.core.import_export import export_press, foammesh_export
        from foammesh.core.import_export import foammesh_records as records
        from foammesh.core.import_export.handoff import snapshot_project

        destination = Path(destination)
        progress = on_progress or (lambda _message: None)
        if destination.suffix.lower() != foammesh_export.SUFFIX:
            raise ValueError(
                f'a FoamMesh file is named <name>{foammesh_export.SUFFIX}; '
                f'{destination.name} is not. Nothing has been exported.')
        if destination.exists() or destination.is_symlink():
            raise RuntimeError(
                f'export destination already exists: {destination}. '
                f'Choose a new file name; nothing has been exported.')
        if not destination.parent.is_dir():
            raise RuntimeError(
                f'the folder {destination.parent} does not exist, so '
                f'{destination.name} cannot be written there. Nothing has '
                f'been exported.')
        # Beside the destination, so it is on the disk the person chose and
        # the runtime is pointed at the folder it would be for a case export.
        staging = destination.with_name(f'.staging-{uuid.uuid4().hex[:8]}')
        token = pipeline_cancel.start(session.case_path)     # DP-7747
        try:
            written = await self._writeCase(
                session, staging, boundaries=boundaries, options=options,
                on_line=on_line, on_progress=on_progress, sidecar=False)
            token.check()
            project = replace(
                snapshot_project(written.db),
                unfinished=mesh_stage.export_note(
                    session.case_path, written.db))
            # R13. Read on the thread that owns the project: what the
            # project says about sizing and layers.
            engine = records.engine_of(written.db, session.case_path)
            sizing = records.sizing_summary(written.db, session.case_path,
                                            engine)
            expansion = records.layer_expansion(written.db, engine)
            progress('Checking the exported mesh')
            check_mesh = await self._checkExported(
                session, staging, on_line=on_line,
                kept_from=written.kept_from)
            token.check()
            progress('Writing the FoamMesh file')
            packed = await asyncio.to_thread(
                self._packFoamMesh, staging, destination,
                source_case=session.case_path, db=project,
                couplings=written.couplings,
                foamcad=foammesh_export.foamcad_origin(project),
                check_mesh=check_mesh, expansion=expansion,
                provenance={'sizing': sizing},
                mesh_layout=written.mesh_layout,
                extrusion=written.extrusion, check=token.check)
            token.check()
            kept = None
            if deliver is not None:
                progress('Updating the project file')

                def keep(packed):
                    # DP-7935. From here a Cancel is too late.
                    export_press.commit(token)
                    return deliver(packed)
                kept = await asyncio.to_thread(keep, destination)
        finally:
            pipeline_cancel.finish(token)
            await _offTheLoop(_removeExportedCase, staging,
                              keep_folder=False)
        if kept is not None:
            destination = Path(kept['path'])
            # DP-7765. The project went into the file after it was packed.
            packed = replace(packed, path=destination,
                             total_bytes=destination.stat().st_size)
        handoff = packed.summary()
        notes = [*written.missing_zones,
                 *_coverageNotes(written.coverage), *spoken_notes(handoff)]
        entry = record_export_event(
            session.case_path, entry_id=foammesh_export.ENTRY_ID,
            destination=destination, total_bytes=packed.total_bytes,
            warnings=[*(handoff.get('warnings') or ()),
                      *(note for note in notes
                        if note not in (handoff.get('warnings') or ()))],
            details={'entry_point': 'authored_export_step',
                     'two_dimensional': options is not None,
                     **written.layout,
                     # DP-6678. What each non-conformal couple joined.
                     'coupling_coverage': list(written.coverage),
                     'notes': notes,
                     'handoff': handoff})
        return {'destination': str(destination),
                'history_entry_id': entry.entry_id,
                'total_bytes': packed.total_bytes,
                'two_dimensional': options is not None,
                'coupling_coverage': list(written.coverage),
                'notes': notes,
                # The manifest inside the file, and its verdict.
                'handoff': handoff,
                **({'project_file': kept} if kept is not None else {})}

    @staticmethod
    def _packFoamMesh(staging, destination, *, source_case, db, couplings,
                      foamcad, check_mesh, expansion, provenance,
                      mesh_layout=None, extrusion=(), check=None):
        """Measure, describe and pack the staged case (a worker thread).

        The layer records are matched to the exported patches, so they are
        read after the manifest's patch list is known: the version 1
        builder is run once here for that list and the packer builds the
        version 2 document from the same case.
        """
        from foammesh.core.import_export import foammesh_export
        from foammesh.core.import_export import foammesh_records as records
        from foammesh.core.import_export.handoff import read_boundary, \
            mesh_regions

        patches = [{'region': name, 'name': entry['name'],
                    'type': str(entry.get('type') or '')}
                   for name, poly_mesh, _kind in mesh_regions(Path(staging))
                   for entry in read_boundary(poly_mesh)]
        layers, layer_record = records.layer_records(
            source_case, patches, expansion=expansion)
        return foammesh_export.pack_openfoam_case(
            staging, destination, source_case=source_case, db=db,
            couplings=couplings, foamcad=foamcad, check_mesh=check_mesh,
            layers=layers or None, layer_record=layer_record,
            provenance=provenance, mesh_layout=mesh_layout,
            extrusion=extrusion, check=check)

    async def _checkExported(self, session, case_root, *, on_line=None,
                             kept_from: str = '') -> dict:
        """The checkMesh summary of the exported case at *case_root*.

        Q-M10 (R13). The case's stored report is reused when the exported
        mesh is byte for byte the mesh it checked; otherwise checkMesh is
        run on the exported mesh, region by region. A check that cannot run
        is recorded as not run, with why: it never stops the export (R14).
        """
        from foammesh.core.import_export import foammesh_records as records
        from foammesh.core.import_export.handoff import mesh_regions
        from foammesh.core.quality.check_stopped import settle_job
        from foammesh.core.quality.checkmesh_parser import parse_checkmesh
        from foammesh.core.quality.checkmesh_service import (
            checkmesh_flags, checkmesh_request)

        case_root = Path(case_root)
        exported = await asyncio.to_thread(
            records.exported_fingerprints, case_root)
        reused, why = await asyncio.to_thread(
            records.reusable_check, session.case_path, exported,
            kept_from=kept_from)
        if reused is not None:
            return reused
        if self._capabilities is None:
            return records.check_summary(
                {}, source=records.NOT_RUN, fingerprints=exported,
                reason='no OpenFOAM runtime is configured')
        # The project's thresholds and extended checks, without anything
        # that writes into the staged case (sets, surfaces, fields) or reads
        # a dictionary the exported case does not hold (-meshQuality).
        try:
            request = checkmesh_request(
                session.state.db, session.case_path,
                write_sets=False, write_all_fields=False,
                write_surfaces=False, mesh_quality=False)
            flags = checkmesh_flags(request=request)
        except Exception:  # noqa: BLE001 - the plain check still answers
            flags = ()
        regions = [name for name, _poly, _kind in mesh_regions(case_root)]
        several = case_root.joinpath('constant', 'regionProperties').is_file()
        results = {}
        import datetime as _datetime
        checked_at = _datetime.datetime.now(_datetime.timezone.utc).strftime(
            '%Y-%m-%dT%H:%M:%SZ')
        for name in regions:
            arguments = (*flags, *(('-region', name) if several else ()),
                         '-case', str(case_root))
            launch = self._capabilities.command(
                'checkMesh', arguments, cwd=case_root)
            log_path = (session.storage_path / 'logs'
                        / f'foammesh-export-checkMesh-{name}.log')
            job = await session.jobs.run(JobRequest(
                name='FoamMesh file export: checkMesh', argv=launch.argv,
                cwd=case_root, mutation=False, log_path=log_path,
                cleanup_argv=launch.cleanup_argv),
                on_line=on_line)
            # DP-7747. A checkMesh stopped by Cancel is no report: what it
            # had printed was kept as the check of this mesh.
            _checkCancelled(session, job)
            output = job.output or ''
            if (not output or job.output_truncated) and log_path.is_file():
                output = log_path.read_text(encoding='utf-8',
                                            errors='replace')
            if not output.strip():
                return records.check_summary(
                    {}, source=records.NOT_RUN, fingerprints=exported,
                    reason=f'checkMesh gave no output on region {name} '
                           f'({job.error or job.status.value}); {why}')
            parsed = parse_checkmesh(output)
            if job.status is not JobStatus.DONE:
                settle_job(parsed, job)                         # DP-8911
            results[name] = parsed.to_dict()
            if kept_from and len(regions) == 1 and not parsed.stopped:
                # DP-7225. Kept against the case's own mesh, so the next
                # export of the same mesh reuses it.
                await asyncio.to_thread(
                    records.keep_export_check, session.case_path, parsed,
                    kept_from=kept_from, command=tuple(launch.argv),
                    log_path=log_path)
        return records.check_summary(
            results, source=records.MEASURED, fingerprints=exported,
            checked_at=checked_at, reason=why)

    async def _writeCase(self, session, destination: Path, *, boundaries=(),
                         options=None, on_line=None, on_progress=None,
                         sidecar: bool = True) -> '_WrittenCase':
        """Write the authored OpenFOAM case at *destination*; record nothing.

        With *sidecar* the version 1 hand-off file is written beside the
        mesh and checked (the folder export). Without it the case is left
        for the caller to describe: the ``.foammesh`` export builds the
        version 2 manifest from the same folder and makes the same check
        there, once.
        """
        # DP-6560. A 2-D export extrudes from the boundaries it is given;
        # with options and no boundaries ``boundaries[0]`` raised IndexError
        # after every OpenFOAM utility had run (HTTP 500 on the local API).
        # Refused here, before anything is staged or launched.
        # DP-6689. A case with no mesh is refused first, in words: the region
        # branch below used to reach splitMeshRegions without one.
        require_mesh_to_export(session.case_path)
        boundaries = _extrusionBoundaries(boundaries, options)
        db = session.state.db
        case_root = _case_root(session.case_path)
        file_system = FileSystem(session.case_path, case_root=case_root)
        #: The layout the run meshed in, which the records name.
        meshed = _exportLayout(session)
        # DP-9296. Pieces that were joined already are not joined again: it
        # took minutes, once for the folder and once more for the project.
        parallel = (
            _ExportLayout(1, meshed.run_id, meshed.source)
            if meshed.isParallelOn() and await asyncio.to_thread(
                _rootHoldsTheWholeMesh, session.case_path)
            else meshed)

        def progress(message):
            _checkCancelled(session)
            if on_progress is not None:
                on_progress(message)
        mesh_layout = _meshLayout(meshed, db)

        # DP-6058. On Gmsh the regions are the typed solids.
        regions = export_regions(db)
        # DP-7743. A 2-D export names its regions as the person sees them.
        words = region_words(regions)
        if options is not None:
            boundaries = [(words.get(name, name), *patches)
                          for name, *patches in boundaries]
        # DP-7502. The final check is told which surfaces became the sides.
        extrusion = (extrusion_sides(
            boundaries, getattr(getattr(options, 'model', None), 'value', ''))
                     if options is not None else ())
        if options is not None:
            _requireSidesOfEveryRegion(regions, boundaries)
            _requireTwoSidesOfAWedge(regions, boundaries, options)
            # DP-7742. Before anything is staged or launched.
            await asyncio.to_thread(_requireSidesOnPlanes, case_root,
                                    parallel, boundaries, options)
        # Plan 49 SR4. The couplings the mesher recorded for after the split
        # -- read here so the preflight below knows every utility this
        # export will launch into the destination before it stages anything.
        try:
            couplings = couplings_module.recorded_couplings(session.case_path)
        except couplings_module.CouplingRefusal as refusal:
            raise RuntimeError(str(refusal)) from refusal
        # DP-6678. A body that is a cell zone inside a region (a rotating or
        # a porous body): its interface is made in the destination, after
        # the mesh is there. What that cannot build is refused here, in
        # words and with its code, before anything is staged or launched.
        # DP-7508. An imported mesh was not made with the zones and sheets of
        # the project, so there is nothing of them to split in it.
        imported = imported_mesh(session.case_path)
        # DP-8034. A body asked for as a cell zone that the mesh has none of
        # is named in the hand-off and in what the export says.
        missing_zones = [] if imported else await asyncio.to_thread(
            asked_zones.export_notes, project_document(db), case_root)
        zone_splits = [] if imported else zone_split.project_splits(
            project_document(db), session.case_path,
            region_count=len(regions), region_words=words)
        # DP-7074. A split changes the mesh after it was reconstructed; the
        # export ships the joined mesh only, so nothing is cut again.
        # DP-6678 (R19). A jump surface (a fan, a porous sheet): its pair of
        # patches is made in the destination too, in the region that holds
        # its faces.
        jump_splits = [] if imported else jump_surfaces.project_jumps(
            project_document(db), session.case_path)
        # DP-6678. In a case of several regions the zone is kept inside
        # its region when the mesh is split into them (``_nestZoneBodies``).
        # DP-7809. A zone no interface names stays in its region too; which
        # region that is may only show in the mesh (``zone_split.place``).
        nested, inner, bodies = {}, [], {}
        if len(regions) > 1:
            # DP-7806. What an export the program ended in left in the mesh.
            recover_cell_zones(case_root)
        if len(regions) > 1 and not imported:
            held = zone_names_of(self._sourceMeshes(file_system, parallel))
            joined = joined_bodies(db)
            inner = zone_split.inner_zones(
                project_document(db), session.case_path, zone_splits,
                held=held, region_words=words, joined=joined)
            if inner:
                bodies = zone_split.zones_of_regions(
                    project_document(db), session.case_path, held=held,
                    region_words=words, joined=joined)
        # DP-562 (0924 rerun). The destination the Export page shows is the
        # case: ``FileSystem(destination)`` put the case one folder deeper, in
        # ``<destination>/case`` -- the project layout of the application this
        # was forked from, whose exported folder was a project holding a case.
        # MEASURED on S6 and G6: ``S6_two_cubes_openfoam/case/constant/...``,
        # and the page, asked about its own destination again, said it
        # already existed. The written case root is the destination now, and
        # since the case is made by replacing that folder, a folder that
        # already holds something is refused before anything is staged.
        _requireEmptyDestination(destination)
        # DP-8755. Asked before the runtime is: a name with a space in it is
        # made a folder there, and then stayed as one of the person's.
        existed = destination.exists()
        # DP-553. The cell zones are made in the destination, so whether
        # ``createZones`` will run there is known, and checked, up front. A
        # tri-surface volume is regenerated only from its own ``<name>.stl``
        # in the meshing case; without one the zone is the mesher's.
        exported = FileSystem(destination, case_root=destination)
        zones = CreateZonesDict(exported, db)
        surfaces = [
            name for name in zones.triSurfaceVolumes()
            if (file_system.triSurfacePath() / surfaceFileName(name)).is_file()]
        zones.build(surfaces)
        # DP-8756. The first bytes of every file of the mesh are read. Opening
        # a large file just written can take seconds, and held the window.
        binary = await _offTheLoop(working_case_binary, case_root)
        _checkCancelled(session)
        self._requireReachableDestination(destination, (
            *(('reconstructPar',) if parallel.isParallelOn() else ()),
            *(('foamFormatConvert',) if binary else ()),
            *(('createZones',) if zones.isBuilt() else ()),
            *(('createNonConformalCouples',) if couplings else ()),
            *(name for name in zone_split.utilities(zone_splits)
              if not (name == 'createNonConformalCouples' and couplings)
              and not (name == 'createZones' and zones.isBuilt())),
            *(name for name in jump_surfaces.utilities(jump_splits)
              if name not in zone_split.utilities(zone_splits)
              and not (name == 'createNonConformalCouples' and couplings)),
            *(('extrudeMesh', 'collapseEdges') if options is not None else ())))

        # DP-6678. What splitMeshRegions leaves in the meshing case beside
        # the region meshes (``cellToRegion`` in ``constant`` and in a time
        # directory ``0``, in every processor directory of a parallel case)
        # is removed when the export has finished or failed. Recorded here,
        # before anything of the export runs there: what is already in the
        # meshing case is never touched.
        leftovers = (SplitLeftovers(case_root, [
            region.value('name') for region in regions.values()])
            if len(regions) > 1 else None)
        if len(regions) > 1:
            # DP-538/DP-539 (MA24-02). ``-cellZonesOnly`` needs every cell in
            # exactly one cell zone, and a snappy mesh seeded from several
            # region points carries none -- Foundation 13 keeps the regions
            # but cannot name them. The zones are made from the region
            # points here, or the export is refused with the reason, before
            # OpenFOAM is started.
            try:
                zones_written = await self._requireRegionZones(
                    session, file_system, regions, parallel, on_line,
                    inner={item.zone: item.may_lie_in(
                        [region.value('name') for region in regions.values()])
                        for item in inner}, bodies=bodies)
            except RuntimeError as error:
                if not isinstance(error.__cause__, RegionZoneError):
                    raise
                # DP-8913. A mesh whose steps have not all run is told so
                # first; its regions are cut out in the castellation.
                missing = mesh_stage.missing_steps(session.case_path, db)
                if not missing:
                    raise
                note = mesh_stage.export_note(session.case_path, db)
                raise RuntimeError(
                    f'{note} It has no regions to split into yet: finish the '
                    f'mesh, then export it.' if 'castellation' in missing
                    else f'{note} {error}') from error
            try:
                progress('Splitting Mesh Regions')
                split_by = ('-cellZonesOnly',)
                if inner:
                    nested = zone_split.place(inner, await _offTheLoop(
                        touched_regions,
                        self._sourceMeshes(file_system, parallel),
                        [item.zone for item in inner]))
                    zones_written = list(zones_written)
                    split_by = await _offTheLoop(
                        self._nestZoneBodies, file_system, parallel,
                        zones_written, nested)
                await self._run(
                    session, 'splitMeshRegions', split_by,
                    cwd=case_root, parallel=parallel, on_line=on_line)
            except BaseException:
                # DP-6678. A split that failed part way: what it wrote goes.
                leftovers.remove()
                raise
            finally:
                # The native mesh is left as the mesher wrote it.
                _removeRegionZoneFiles(zones_written)
        else:
            progress('Copying Files')
            try:
                await self._stageMesh(file_system, parallel)
            except BaseException:
                self._dropStagedMesh(file_system, parallel)
                raise
        # DP-7225. Which mesh a one-region serial export was copied from,
        # so the final check can be the case's own when nothing below
        # changes the mesh's shape.
        kept_from = ''
        if (len(regions) == 1 and not parallel.isParallelOn()
                and options is None and not couplings and not zone_splits
                and not jump_splits):
            kept_from = await asyncio.to_thread(
                self._sourceFingerprint, file_system)

        # DP-6564. What this export puts at the destination is removed if a
        # step after it fails (createZones, createNonConformalCouples,
        # reconstructPar, extrudeMesh, collapseEdges...): a partial case with
        # no couples and no hand-off sidecar was imported by FoamFlow as an
        # ordinary mesh, and a retry met "destination already exists". An
        # empty folder that was there before is left there, empty. The
        # hand-off check refusing (HandoffVerificationError) keeps the case
        # and its sidecar on purpose, so the verdict can be read beside it.
        try:
            destination.mkdir(parents=True, exist_ok=True)
            exported.createCase(resource.file('openfoam/case'))
            if len(regions) > 1:
                RegionProperties(exported.caseRoot(), db).build().write()
                _writeRegionSolvers(exported.caseRoot(), regions)

            if on_progress is not None:
                # DP-7747. No place to end at: the mesh staged in the
                # meshing case has to be moved out of it first.
                on_progress('Exporting Files')
            output_path = (self._regionMeshRoot(file_system, regions)
                           if len(regions) > 1 and not parallel.isParallelOn()
                           else file_system.timePath(self.OUTPUT_TIME))
            if parallel.isParallelOn():
                for index in range(parallel.np()):
                    processor = exported.processorPath(index, False)
                    processor.mkdir()
                    constant = processor / Directory.CONSTANT_DIRECTORY_NAME
                    if len(regions) > 1:
                        # DP-5752. A parallel split leaves each processor's
                        # region meshes in that processor's directory.
                        root = self._regionMeshRoot(file_system, regions, index)
                        constant.mkdir()
                        for region in regions.values():
                            move_retrying(root / region.value('name'), constant)
                    else:
                        move_retrying(
                            file_system.timePath(self.OUTPUT_TIME, index),
                            constant)
                # DP-229. ``reconstructPar`` reads ``system/decomposeParDict``
                # from the case it is pointed at, and the exported case template
                # (``src/resources/openfoam/case``) carries no such file, so the
                # reconstruct step in the destination had nothing to read. It is
                # written here from the layout this export is reproducing, before
                # the utility is launched, and it adds no command of its own.
                decomposition.write(
                    exported.caseRoot(), parallel.np(),
                    decomposition.DecompositionSettings.read(db))
                progress('Reconstructing exported mesh')
                await self._run(
                    session, 'reconstructPar',
                    ('-constant', '-noFields',
                     *(('-allRegions',) if len(regions) > 1 else ()),
                     '-case', str(exported.caseRoot())),
                    cwd=exported.caseRoot(), on_line=on_line)
                # DP-7074 (user, 2026-12-17). A mesh made on several cores is
                # saved joined: the pieces were only the way to the joined
                # mesh, and every later step works on that one.
                await asyncio.to_thread(_dropPieces, exported.caseRoot())
                joined = self._meshSourcePath(file_system)
                if len(regions) <= 1 and joined is not None:
                    # DP-9013. reconstructPar joins cellLevel and pointLevel,
                    # not the cell size they count from.
                    await asyncio.to_thread(
                        carry_level0_edge,
                        joined / Directory.POLY_MESH_DIRECTORY_NAME,
                        exported.polyMeshPath())
            elif len(regions) > 1:
                for region in regions.values():
                    move_retrying(output_path / region.value('name'), exported.constantPath())
            else:
                move_retrying(
                    output_path / Directory.POLY_MESH_DIRECTORY_NAME,
                    exported.polyMeshPath())
            await asyncio.to_thread(_dropCellMap, exported.caseRoot())

            # Plan 50 IP15 (DP-6424): a binary working case is converted, not
            # copied, before any later step reads or rewrites the exported mesh.
            await self._convertToAscii(session, exported, regions, progress,
                                       on_line)
            if len(regions) > 1 and not imported and not are_solids(regions):
                # DP-8948. A face of one region on a boundary of another.
                missing_zones = [*missing_zones, *await _offTheLoop(
                    _strayFaces, exported, regions, snapshot_project(db),
                    session.case_path)]
            # DP-8090. A 2D mesh is made again from one patch, and an
            # imported one was not made with the option.
            keep = (frozenset() if options is not None or imported
                    else _emptyPatchesToKeep(exported, regions, db,
                                             session.case_path))

            kept = (self._keepZoneBodies(exported, regions, nested)
                    if nested else ())
            zones.leaveOut(self._zonesOfTheMesher(
                exported, regions, zones, zone_splits, nested))
            await self._createCellZones(
                session, file_system, exported, zones, surfaces, regions,
                progress, on_line, keep=kept)

            # DP-5760/DP-5784. A hand-ticked interface is no longer joined into a
            # cyclic pair; a mesh still holding one is refused.
            _refuseLegacyInterfaces(exported, regions, db)
            # DP-6678. The cell-zone interfaces: the face zone around each
            # zone, and for a non-conformal one the pair of patches it is
            # split into. Their couples go into the one dictionary below.
            zone_splits = await self._splitZoneInterfaces(
                session, exported, zone_splits, progress, on_line)
            # DP-6678 (R19). The jump surfaces: each face zone into its
            # pair of patches, in the region that holds it.
            jump_splits = await self._splitJumpSurfaces(
                session, exported, regions, jump_splits, progress, on_line)
            zone_entries = [*zone_split.couple_entries(zone_splits),
                            *jump_surfaces.couple_entries(jump_splits)]
            coverage = []
            if couplings or zone_entries:
                # DP-6678. Every couple of the one dictionary is measured
                # here: a couple that joined nothing refuses the export.
                coverage = await self._coupleAfterSplit(
                    session, exported, regions, couplings, progress, on_line,
                    extra_entries=zone_entries,
                    labels=_coupleLabels(zone_splits, jump_splits)) or []
            # Read back from disk: a split or a couple that did not happen
            # refuses the export here, and what did is the hand-off's record.
            couplings = [*couplings, *await _offTheLoop(
                zone_split.verify,
                zone_splits, self._zoneMeshes(exported, zone_splits))]
            if jump_splits:
                # A case with no jump surface asks nothing of the exported
                # case here: no path is read for it.
                couplings = [*couplings, *await _offTheLoop(
                    jump_surfaces.verify, jump_splits,
                    _exportedPolyMeshes(exported, regions))]
            # DP-6678. Each record carries what was measured for it, so the
            # hand-off says it on the relation.
            couplings = couplings_module.with_coverage(couplings, coverage)

            if options is not None:
                if len(regions) > 1 and not imported:
                    # DP-7740. The final check cannot ask this of a slice.
                    points = inside_points(session.case_path,
                                           _region_records(db))
                    faults = points and await asyncio.to_thread(
                        placement.region_faults,
                        _exportedPolyMeshes(exported, regions), points)
                    wrong = [said for _name, said, sure in faults or ()
                             if sure]
                    if wrong and not are_solids(regions):
                        raise RuntimeError(
                            ' '.join(wrong)
                            + ' Nothing has been exported.')
                progress('Extruding Mesh')
                if len(regions) > 1:
                    for region_name, first, second in boundaries:
                        await exported.createRegionSystemDirectory(region_name)
                        turned = _outwardOptions(
                            exported, regions, (region_name, first, second),
                            options)
                        ExtrudeMeshDict(exported).build(first, second, turned).write()
                        await self._run(
                            session, 'extrudeMesh',
                            ('-region', region_name, '-dict',
                             'system/extrudeMeshDict'),
                            cwd=exported.caseRoot(), on_line=on_line)
                        # DP-6562. Each region is collapsed as the single
                        # region is: a wedge touching the axis keeps
                        # degenerate axis faces otherwise. Same v13 contract
                        # (no ``-overwrite``); the dictionary is put where a
                        # ``-region`` utility reads it, ``system/<region>``,
                        # as createZones' is, and left in ``system`` too.
                        _writeRegionCollapseDict(exported, region_name)
                        await self._run(
                            session, 'collapseEdges', ('-region', region_name),
                            cwd=exported.caseRoot(), on_line=on_line)
                else:
                    turned = _outwardOptions(
                        exported, regions, boundaries[0], options)
                    ExtrudeMeshDict(exported).build(
                        boundaries[0][1], boundaries[0][2], turned).write()
                    await self._run(
                        session, 'extrudeMesh', cwd=exported.caseRoot(),
                        on_line=on_line)
                    CollapseDict(exported).create()
                    # Same v13 contract as createPatch above: `collapseEdges
                    # -help` reports `-overwrite` as deprecated and in-place
                    # overwriting as the default.
                    await self._run(
                        session, 'collapseEdges', (),
                        cwd=exported.caseRoot(), on_line=on_line)

            if not kept_from or kept_from not in _CELLS_HAVE_VOLUME:
                # DP-9296. Seconds to minutes on a large mesh: it is named.
                progress('Checking cell volumes')
                await asyncio.to_thread(_refuseCellsWithoutVolume, exported,
                                        regions)
                if kept_from:
                    _CELLS_HAVE_VOLUME.add(kept_from)
            # Only the staged time directory is ours to delete; when
            # splitMeshRegions wrote into `constant` that is the source case's own
            # directory, and the region meshes have already been moved out of it.
            if output_path == file_system.timePath(self.OUTPUT_TIME):
                rmtree(output_path)
            rmtree(exported.polyMeshPath() / 'sets')
            removeVoidBoundaries(exported.caseRoot(),
                                 **({'keep': keep} if keep else {}))
            if not imported:                                    # DP-8965
                await _offTheLoop(
                    _leaveOutEmptyZones, exported, regions,
                    snapshot_project(db), session.case_path)
            # Plan 49 SR6. The hand-off sidecar and the final check, as a separate
            # step after the export has finished: it reads what is on disk and
            # changes none of it, writes constant/foammesh_handoff.json, and
            # refuses (after writing it) an export that does not carry the
            # authored roles and relations.
            # DP-6678. What only an extra checkMesh check found at the
            # Quality step is listed in the sidecar's warnings by name.
            # DP-8353. The project is read here, on the thread that owns it.
            handoff = (await _offTheLoop(
                write_openfoam_handoff,
                exported.caseRoot(), source_case=session.case_path,
                db=replace(snapshot_project(db),
                           unfinished=mesh_stage.export_note(
                               session.case_path, db)),
                couplings=couplings, mesh_layout=mesh_layout,
                extrusion=extrusion,
                check_warnings=await asyncio.to_thread(
                    _storedExtraCheckWarnings, session.case_path)
                + missing_zones,
                check_stopped=await asyncio.to_thread(
                    _storedCheckStop, session.case_path),
            )).summary() if sidecar else None
        except HandoffVerificationError:
            raise
        except BaseException:
            await _offTheLoop(_removeExportedCase, destination,
                              keep_folder=existed)
            if len(regions) == 1:
                self._dropStagedMesh(file_system, parallel)
            raise
        finally:
            # DP-6678. Finished or failed, the meshing case holds nothing
            # the region split made.
            if leftovers is not None:
                leftovers.remove()
        return _WrittenCase(
            missing_zones=tuple(missing_zones),
            handoff=handoff, couplings=couplings, db=db,
            coverage=tuple(coverage), mesh_layout=mesh_layout,
            extrusion=extrusion,
            kept_from=kept_from if not coverage else '',
            layout=export_layout_details(
                meshed.source, meshed.run_id, meshed.np(), False))
