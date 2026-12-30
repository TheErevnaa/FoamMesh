#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Headless OpenFOAM case generation from project state.

Reads the project configuration (the SimpleDB) + a geometry bounding box and
produces deterministic OpenFOAM v13 dictionaries (blockMesh, snappyHexMesh,
surfaceFeatures, decomposePar) via the dict_format serializer — no Qt, no
``app.window`` coupling. This is the headless counterpart to the GUI dict writers
and is what the API/CLI use to generate a case.
"""
from __future__ import annotations

import contextlib
import hashlib
import difflib
import json
import logging
import math
import mmap
import os
import re
import shutil
import time
from dataclasses import dataclass, replace as _replace_dataclass
from pathlib import Path
from uuid import uuid4

from . import background_mesh
from .dict_format import format_dictionary_file
from foammesh.core.geometry import exact_points
from foammesh.core.layer_patterns import (
    CORRECT_THE_PATTERN, PatternError, matching_patches, quoted_key,
    unmatched_alternatives)
from foammesh.core.meshing.layers_default import is_no_wall
from foammesh.core.quantities import (
    agreeing, count_text, format_group, names_text, place_text)
from foammesh.core.mesh import body_bore, fine_zone
from foammesh.core.naming import humanise_option, split_words
from foammesh.db import volume_bands
from foammesh.support.error_words import error_words
from foammesh.core.mesh.zone_names import (  # noqa: F401 - CHT2: one rule, re-exported
    cell_zone_names, cell_zone_word, cell_zone_words, shape_word)
from .snappy_controls import (
    BACKGROUND_PATCH_GROUP, BOUNDARY_FACES, DEBUG_FLAGS, WRITE_FLAGS)
from .target import FoamTarget, DEFAULT_TARGET, mesh_quality_controls
from .surface_roles import SurfaceRoleRefusal

logger = logging.getLogger(__name__)


#: CHT1. The characters ``word::valid`` refuses (OpenFOAM ``word.H``).
_NOT_IN_A_WORD = re.compile(r"""[\s"'/;{}]""")


#: DP-8123. The opening line of an STL solid that is followed by a facet.
_DRAWN_SOLID = re.compile(
    rb'^[ \t]*solid[ \t]+([^\r\n]*)\r?\n(?=\s*facet)', re.I | re.M)


def _words(name) -> str:
    """DP-8733. ``subsetBoxMin`` as "subset box min"."""
    return ' '.join(split_words(name)).lower()


def foam_word(name) -> str:
    """The solid name as OpenFOAM's STL reader keys it: refused characters gone.

    CHT1. A staged solid ``solid Visualization Toolkit generated SLA File``
    is read by OpenFOAM as region ``VisualizationToolkitgeneratedSLAFile``
    (MEASURED, DP-486's "valid region" line), but the ``regions`` entry was
    keyed on the name as FoamMesh read it, four words and three blanks: the
    dictionary did not parse (``keyword castellatedMeshControls is
    undefined``). The key is written the way snappy will look it up.
    """
    return _NOT_IN_A_WORD.sub('', str(name)) or str(name)


_DEFAULT_MESH_QUALITY: dict | None = None


def _default_mesh_quality() -> dict:
    """The ``meshQuality`` section of a new project, as the fingerprints read
    it (Plan 37 UF15: the snap fingerprint carries the limits only when they
    differ from these)."""
    global _DEFAULT_MESH_QUALITY
    if _DEFAULT_MESH_QUALITY is None:
        import yaml
        from foammesh.db.configurations import Configurations
        from foammesh.db.configurations_schema import schema

        fresh = Configurations(schema)
        fresh.createData()
        document = yaml.safe_load(fresh.toYaml())
        _DEFAULT_MESH_QUALITY = (
            dict(document.get('meshQuality', {}) or {})
            if isinstance(document, dict) else {})
    return _DEFAULT_MESH_QUALITY


@dataclass(frozen=True)
class DictionaryManifest:
    files: tuple[dict[str, object], ...]
    target: str
    surfaces: tuple[dict[str, object], ...] = ()
    fluid_seed: tuple[float, float, float] | None = None
    bbox: tuple[float, float, float, float, float, float] | None = None
    configuration_sha256: str | None = None
    stage_sha256: dict[str, str] | None = None
    warnings: tuple[dict[str, object], ...] = ()
    #: Who set the cell limit written (``CaseBuilder.cell_limit_source``).
    cell_limit_source: str | None = None

    def to_dict(self) -> dict:
        return {
            'cell_limit_source': self.cell_limit_source,
            'schema_version': 2,
            'target': self.target,
            'files': list(self.files),
            'surfaces': list(self.surfaces),
            'fluid_seed': (
                list(self.fluid_seed)
                if self.fluid_seed is not None else None),
            'bbox': list(self.bbox) if self.bbox is not None else None,
            'configuration_sha256': self.configuration_sha256,
            'stage_sha256': dict(self.stage_sha256 or {}),
            'warnings': list(self.warnings),
        }


#: DP-6678. A file a WSL tool has just read, and the folder holding it, stay
#: held by the WSL file server for a moment after the tool has ended:
#: MEASURED about 0.15 s. ``os.replace`` onto such a file is refused
#: meanwhile with ``[WinError 5] Access is denied``, which stopped a
#: re-stage of ``surface_<id>.stl`` straight after a utility had read it.
#: The swap is tried again every 40 ms for about one second.
REPLACE_ATTEMPTS = 26
REPLACE_RETRY_DELAY = 0.04


def replace_retrying(source, destination, *, attempts=None, sleep=time.sleep,
                     replace=os.replace):
    """``os.replace``, tried again briefly while Windows refuses the swap.

    Only ``PermissionError`` is retried (``[WinError 5]`` access denied and
    ``[WinError 32]`` sharing violation both are one); any other error is
    raised at once. A refusal that outlasts the tries is raised as it first
    came, so a real holder is never hidden behind the pause.
    """
    tries = REPLACE_ATTEMPTS if attempts is None else max(1, int(attempts))
    first = None
    for attempt in range(tries):
        try:
            return replace(source, destination)
        except PermissionError as error:
            first = first or error
            if attempt == tries - 1:
                break
            sleep(REPLACE_RETRY_DELAY)
    raise first


def _stl_solid_blocks(path) -> dict:
    """``{solid name: [block bytes, ...]}`` of an ASCII STL (Plan 37 #2(a))."""
    blocks: dict = {}
    name = None
    current: list = []
    with Path(path).open('rb') as stream:
        for raw in stream:
            line = raw.strip()
            lowered = line.lower()
            if name is None and (lowered[:6] == b'solid ' or lowered == b'solid'):
                name = line[5:].strip().decode('utf-8', 'replace')
                current = [raw if raw.endswith(b'\n') else raw + b'\n']
                continue
            if name is None:
                continue
            current.append(raw if raw.endswith(b'\n') else raw + b'\n')
            if lowered.startswith(b'endsolid'):
                blocks.setdefault(name, []).append(b''.join(current))
                name = None
                current = []
    return blocks


def _drawn_solids(path) -> set:
    """The names of the solids of an ASCII STL that have a triangle.

    Empty for any other file. One search of the file and not a line by line
    read, because every case is staged through this.
    """
    path = Path(path)
    if path.suffix.lower() != '.stl' or not path.stat().st_size:
        return set()
    with path.open('rb') as stream, mmap.mmap(
            stream.fileno(), 0, access=mmap.ACCESS_READ) as content:
        if content[:5].lower() != b'solid':
            return set()
        return {match.group(1).strip().decode('utf-8', 'replace')
                for match in _DRAWN_SOLID.finditer(content)}


def group_manifest_path(case_dir) -> Path:
    """The generated case's own group manifest.

    The prepared store publishes an immutable group manifest per revision;
    this is the case-level copy of it, plus the interface pairs the project
    authored after preparation. Keeping it beside the case is what lets the
    non-conformal step read groups and pairs from one document without
    reopening -- or invalidating -- the prepared revision.
    """
    return Path(case_dir) / 'foammesh' / 'geometry' / 'group-manifest.json'


def staged_surface_plan(prepared_geometry) -> tuple[dict, ...]:
    """The surface files :meth:`CaseBuilder.stage_tri_surfaces` would stage.

    DP-6071. The same ``{name, file, groups, geometry_id}`` records, one per
    prepared source with the groups imported from it, read off the prepared
    revision (an object, or its ``to_dict`` mapping) without copying a file.
    """
    if isinstance(prepared_geometry, dict):
        manifest = prepared_geometry.get('manifest') or {}
        groups = (prepared_geometry.get('group_manifest') or {}).get(
            'groups') or ()
    else:
        manifest = getattr(prepared_geometry, 'manifest', None) or {}
        groups = (getattr(prepared_geometry, 'group_manifest', None)
                  or {}).get('groups') or ()
    by_geometry: dict[str, list[dict]] = {}
    for group in groups:
        if isinstance(group, dict):
            by_geometry.setdefault(group.get('geometry_id'), []).append(
                dict(group))
    planned = []
    for source in manifest.get('sources') or ():
        if not isinstance(source, dict) or 'geometry_id' not in source:
            continue
        name = (source.get('surface_prepared_name')
                or source.get('prepared_name') or '')
        suffix = Path(str(name)).suffix.lower() or '.stl'
        planned.append({
            'name': f"surface_{source['geometry_id']}",
            'file': f"surface_{source['geometry_id']}{suffix}",
            'groups': tuple(by_geometry.get(source['geometry_id'], ())),
            'geometry_id': source['geometry_id']})
    return tuple(planned)


def _closes(triangles, coordinates) -> bool:
    """Is the surface closed: does every edge lie on two triangles?

    Corners are matched by place, to a millionth of the surface's size, since
    an STL file repeats them for every triangle.
    """
    if not triangles:
        return False
    low = [min(point[axis] for point in coordinates) for axis in range(3)]
    high = [max(point[axis] for point in coordinates) for axis in range(3)]
    step = math.dist(low, high) * 1e-6
    if not step > 0.0:
        return False
    where = [tuple(round((point[axis] - low[axis]) / step)
                   for axis in range(3)) for point in coordinates]
    edges: dict[tuple, int] = {}
    for triangle in triangles:
        corners = [where[node] for node in triangle]
        if len(set(corners)) < 3:
            continue
        for first, second in zip(corners, corners[1:] + corners[:1]):
            edge = (min(first, second), max(first, second))
            edges[edge] = edges.get(edge, 0) + 1
    return bool(edges) and all(count % 2 == 0 for count in edges.values())


class CaseBuilder:
    def __init__(self, db, bbox, *, target: FoamTarget = DEFAULT_TARGET,
                 surface_file: str = 'geometry.stl'):
        self.db = db
        self.bbox = bbox
        self.target = target
        self.surface_file = surface_file
        self.surfaces = ({'name': Path(surface_file).stem,
                          'file': surface_file, 'groups': (),
                          'geometry_id': None},)
        self.prepared_geometry = None
        self.warnings: list[dict[str, object]] = []
        #: The ranks a run will actually start, when the caller knows them.
        #: Plan 31 CP-07: left ``None``, the decomposition is written serial
        #: rather than guessed from the CPU ceiling, so the dictionary never
        #: claims a rank count no launcher agreed to.
        self.requested_ranks: int | None = None
        #: Plan 37 UF19. The case the dictionaries are for, once a caller has
        #: named one. A relative ``addFeaturesFile`` resolves against it.
        self.case_dir: Path | None = None
        #: Plan 50 IP3. Where the last written ``maxGlobalCells`` came from:
        #: ``'user'``, ``'memory'`` or ``'safe_maximum'`` (see _cell_limits).
        self.cell_limit_source: str | None = None

    # -- generation warnings ------------------------------------------------
    def warn(self, code: str, message: str, *, field_id: str = '',
             requested=None, applied=None, severity: str = 'warning') -> None:
        """Record a deviation between what was asked for and what was written.

        Plan 26 WP2.2. This list was initialised, serialised into every
        manifest and rendered under "Validation warnings:" by the Effective
        Meshing Setup dialog -- and nothing ever appended to it, so a working
        display sat permanently empty and every silent substitution below
        looked like an exact translation of the request.

        The shape is stable so the GUI, the CLI and the API can all read it
        without each inventing a format: a machine-readable ``code``, the
        ``field_id`` a user would go and change, and the requested and applied
        values side by side so the substitution is visible rather than merely
        described.
        """
        entry = {'code': code, 'severity': severity, 'message': message,
                 'field_id': field_id}
        if requested is not None:
            entry['requested'] = requested
        if applied is not None:
            entry['applied'] = applied
        if entry not in self.warnings:
            self.warnings.append(entry)

    # helpers --------------------------------------------------------------
    def _v(self, path, default=None):
        try:
            v = self.db.getValue(path)
            return v if v is not None else default
        except Exception:
            return default

    def _required(self, path):
        """A value the configuration must hold: its schema gives every new
        case one, so a missing one is a real failure, named by its path
        (Plan 50 IP8, DP-6232). The writer keeps no value of its own."""
        try:
            value = self.db.getValue(path)
        except (KeyError, LookupError) as error:
            raise ValueError(
                f'The configuration holds no value for {path}, so the '
                'mesh dictionaries cannot be written.') from error
        if value is None or str(getattr(value, 'value', value)).strip() == '':
            raise ValueError(
                f'The configuration holds no value for {path}, so the '
                'mesh dictionaries cannot be written.')
        return value

    def _int(self, path, default: int) -> int:
        value = self._v(path, default)
        try:
            return int(float(value))
        except (TypeError, ValueError, OverflowError):
            return int(default)

    def _elements(self, path) -> dict:
        """The configuration collection *path*, or ``{}`` when it holds none.

        Plan 50 IP23 (ST-6, DP-6235). Only a collection the configuration
        does not hold is "none". Any other failure used to read as "none" as
        well, so a corrupt row dropped its whole collection from the
        dictionaries without a word; it now fails them, named.
        """
        try:
            return dict(self.db.getElements(path))
        except LookupError:
            return {}
        except Exception as error:  # noqa: BLE001 - reported, then raised
            logger.warning('configuration collection %s could not be read',
                           path, exc_info=True)
            raise ValueError(
                f'The configuration collection {path} could not be read '
                f'({error_words(error)}), so the mesh '
                f'dictionaries cannot be written.') from error

    @staticmethod
    def _enum_value(value):
        return getattr(value, 'value', value)

    @staticmethod
    def _item_value(item, name, default=None):
        try:
            value = item.value(name)
            return getattr(value, 'value', value)
        except Exception:
            return default

    @staticmethod
    def _item_element(item, name):
        try:
            return item.element(name)
        except Exception:
            return None

    def _collection_item(self, path, key):
        if key is None:
            return None
        collection = self._elements(path)
        if key in collection:
            return collection[key]
        token = str(key)
        for candidate, value in collection.items():
            if str(candidate) == token:
                return value
        return None

    #: The reading :meth:`_one_reading` holds, or ``None`` outside it.
    _reading: dict | None = None

    @contextlib.contextmanager
    def _one_reading(self):
        """Read the configuration once for every fingerprint taken inside.

        DP-7663. Each stage's fingerprint writes the whole configuration as
        text and reads it back; six stages in a row held the window for up to
        0.9 s at the end of a run, for one and the same configuration.
        """
        if self._reading is not None:
            yield
            return
        self._reading = {}
        try:
            self._reading = {'sha256': self._configuration_sha256(),
                             'document': self._configuration_document()}
            yield
        finally:
            self._reading = None

    def _configuration_sha256(self) -> str:
        if self._reading and 'sha256' in self._reading:
            return self._reading['sha256']
        try:
            value = self.db.toYaml()
        except Exception:
            value = repr(self.db)
        return hashlib.sha256(str(value).encode('utf-8')).hexdigest()

    def _configuration_document(self) -> dict:
        if self._reading and 'document' in self._reading:
            return self._reading['document']
        try:
            import yaml
            document = yaml.safe_load(self.db.toYaml())
            return document if isinstance(document, dict) else {}
        except Exception:
            return {}

    def stage_input_sha256(self, stage: str, *, narrow: bool = True) -> str:
        """Fingerprint only the fields capable of changing one stage.

        ``narrow=False`` is the surfaceFeatures fingerprint as it was recorded
        before Plan 37 UF20 (every refinement-surface field), which
        :meth:`_stage_is_current` still accepts so a run recorded then is not
        made stale by the narrowing alone.
        """
        document = self._configuration_document()
        geometry = document.get('geometry', {})
        refinement_surfaces = (
            document.get('castellation', {}).get('refinementSurfaces', {}))

        def geometry_fields(*extra: str) -> dict:
            names = (
                'name', 'gType', 'shape', 'cfdType', 'nonConformal',
                'interRegion', 'point1', 'point2', 'radius') + extra
            # Plan 49 SR4. The role a surface is written from, and its
            # purpose and mesh type -- only where a row holds them, so a
            # project that never stored a role keeps its fingerprint.
            roles = ('surfaceRole', 'boundaryCategory', 'meshPatchType',
                     'intentState')
            return {
                str(key): {
                    **{name: value.get(name) for name in names},
                    **{name: value.get(name) for name in roles
                       if value.get(name) not in (None, '')},
                    **self._shape_option_fingerprint(value)}
                for key, value in geometry.items()
                if isinstance(value, dict)
            }

        # R83. Every stage used to fingerprint one shared field list that
        # included `layerGroup` and `slaveLayerGroup`. Those two say which
        # boundary-layer group a surface belongs to and reach only the
        # addLayers stage -- but because castellation hashed them too,
        # assigning surfaces to a boundary-layer group (the one thing the
        # Boundary Layers task exists to do) changed castellation's
        # fingerprint and marked it stale. `layers` then refused to run at
        # all: "upstream mesh stages are stale and must be rerun first:
        # castellation". MEASURED on venturi.stl -- castellation and snap had
        # both completed, a 3-layer group was added, and Run & Proceed failed
        # with exactly that message. Re-running castellation would in turn
        # mark snap stale, so the workflow could never reach a layered mesh
        # by following its own prescribed order. Each stage now hashes only
        # the geometry fields it actually consumes.
        castellation_geometry = geometry_fields('castellationGroup')
        # DP-5712. The feature-snap choice is hashed as the two switches it
        # is written as -- the spelling snap was stored in before -- so a
        # project that meshed before the choice existed keeps its snap
        # fingerprint, and only a project whose dictionary changes (both
        # switches on, which now opens as explicit) reads stale.
        snap_section = dict(document.get('snap', {}) or {})
        if 'featureSnapping' in snap_section:
            from foammesh.db.configurations_schema import featureSnapSwitches
            implicit, explicit = featureSnapSwitches(
                snap_section.pop('featureSnapping'))
            snap_section['implicitFeatureSnap'] = implicit
            snap_section['explicitFeatureSnap'] = explicit
        layer_geometry = geometry_fields(
            'castellationGroup', 'layerGroup', 'slaveLayerGroup')
        # Plan 37 UF16. An exclude point changes which cells castellation
        # keeps, so the list is in the castellation payloads -- and left out
        # while empty, so a project without one keeps the fingerprint it
        # already recorded.
        castellation = dict(document.get('castellation', {}) or {})
        if not castellation.get('excludePoints'):
            castellation.pop('excludePoints', None)
        # Plan 40 UXA2. `defaulted` records that the case was given its
        # "walls" refinement group once; the mesher never reads it. Hashed,
        # it made every castellation and snappyHexMesh fingerprint recorded
        # before UXA2 stale -- a saved case migrates it to true -- and the
        # walls group being made staled castellation a second time.
        castellation.pop('defaulted', None)
        # Plan 50 IP27 (DP-6390). The first-layer-height values reach the
        # dictionary only while their mode is picked; in relative mode they
        # are left out, so every layers and snappyHexMesh fingerprint already
        # recorded stays current.
        add_layers = dict(document.get('addLayers', {}) or {})
        if not self._first_layer_height_mode():
            for key in self.FIRST_LAYER_KEYS:
                add_layers.pop(key, None)
        base_grid = dict(document.get('baseGrid', {}) or {})
        if self._fine_zone_method() == fine_zone.NONE:
            # Plan 58. Not read, so not hashed: a grid without a fine zone
            # keeps the fingerprint it recorded.
            base_grid.pop('fineZone', None)
        block_mesh = {'baseGrid': base_grid}
        # Plan 50 IP26 (DP-6425). The derived block's default clearance
        # depends on whether the geometry is closed, which baseGrid does not
        # say; it is hashed only where it applies, so every other project
        # keeps the fingerprint it recorded.
        if self._default_clearance_in_force():
            block_mesh['defaultClearanceCells'] = self.DEFAULT_CLEARANCE_CELLS
        # DP-7266. An Auto cell size is worked out from the Mesh size choice.
        if self._target_mode() and self._typed_target() is None:
            from foammesh.db.configurations_schema import MeshSizePreset
            preset = self._enum_value(self._v('mesh/sizePreset'))
            if preset not in (None, '', MeshSizePreset.MEDIUM.value):
                block_mesh['sizePreset'] = preset
        payloads = {
            'blockMesh': block_mesh,
            'surfaceFeatures': {
                # Plan 37 UF20. Only what surfaceFeaturesDict reads from a
                # refinement row: its includedAngle. The whole row used to go
                # in, so editing a refinement *level* on an unlocked
                # Castellation made the extraction upstream of it stale, and
                # Castellate & Proceed refused -- "upstream mesh stages are
                # stale and must be rerun first: surfaceFeatures" -- while the
                # outline showed Surface features passed and locked.
                'refinementSurfaces': (
                    self._feature_angles(refinement_surfaces)
                    if narrow else refinement_surfaces),
                'surfaces': self.surfaces,
            },
            'castellation': {
                'castellation': castellation,
                'geometry': castellation_geometry,
                'region': document.get('region', {}),
                'surfaces': self.surfaces,
            },
            'snappyHexMesh': {
                'castellation': castellation,
                'snap': snap_section,
                'addLayers': add_layers,
                'meshQuality': document.get('meshQuality', {}),
                'geometry': layer_geometry,
                'region': document.get('region', {}),
                'surfaces': self.surfaces,
            },
            'snap': {
                'snap': snap_section,
                'surfaces': self.surfaces,
            },
            'layers': {
                'addLayers': add_layers,
                'meshQuality': document.get('meshQuality', {}),
                'geometry': layer_geometry,
                'surfaces': self.surfaces,
            },
            'checkMesh': {
                'meshQuality': document.get('meshQuality', {}),
            },
        }
        if stage not in payloads:
            raise ValueError(f'unknown stage fingerprint: {stage}')
        if stage == 'snap':
            # Plan 37 UF15. The snap motion smoother reads
            # meshQualityControls and reverts a displacement that breaches
            # one, so the limits are a snap input as much as `snap` is: an
            # edit has to make a recorded snap stale, or Proceed carried on
            # from a snapped mesh made with the old limits. Only when they
            # differ from the shipped ones, so a run recorded before this at
            # the defaults keeps the fingerprint it recorded.
            # DP-9233. All but the relaxed block, which only the layers
            # read: hashed, it made Snap out of date after a relaxed limit.
            default = _default_mesh_quality()
            quality = dict(document.get('meshQuality', {}) or {})
            if 'relaxed' in default:
                quality['relaxed'] = default['relaxed']
            if quality != default:
                payloads[stage]['meshQuality'] = quality
        if stage == 'surfaceFeatures':
            # DP-1056. The payload above predates every surfaceFeatures
            # option, so changing a filter, a subset box or an added feature
            # file left the extraction -- and every mesh snapped to its edges
            # -- reading as current. The options go in as the dictionary
            # renders them, and only when there are any, so a project that
            # never touched them keeps the fingerprint it already recorded.
            options = self._surface_feature_option_fingerprint()
            if options:
                payloads[stage]['options'] = options
            pieces = self._feature_piece_fingerprint()
            if pieces:
                payloads[stage]['feature_pieces'] = pieces
        if stage in ('castellation', 'snappyHexMesh'):
            # DP-7266. The surface search settings and snappyHexMesh's own
            # output switches, as the dictionary renders them and only when
            # there are any.
            options = {**self._surface_option_fingerprint(),
                       **self._advanced_options()}
            if options:
                payloads[stage]['options'] = options
            # Plan 49 SR4. A relation decides which surfaces are cut as
            # zones, baffles or left out; only when there are any.
            relations = document.get('surfaceRelations')
            if relations:
                payloads[stage]['surfaceRelations'] = (
                    self._relation_fingerprint(relations))
        if stage in ('blockMesh', 'castellation', 'snappyHexMesh'):
            # Plan 37 UF14. The farfield's shape, dimensions, transform and
            # role, and the geometry extent an auto centre follows -- the
            # derived block grows with it, and castellation cuts along it.
            # Only when there is one, so every other project keeps the
            # fingerprint it already recorded.
            from foammesh.core.mesh import snappy_farfield

            spec = snappy_farfield.active(self.db)
            if spec is not None:
                payloads[stage]['farfield'] = spec.fingerprint(
                    snappy_farfield.geometry_revision(self.bbox))
        encoded = json.dumps(
            payloads[stage], sort_keys=True, separators=(',', ':'),
            ensure_ascii=False, default=str).encode('utf-8')
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _relation_fingerprint(relations: dict) -> dict:
        """DP-7804. The pairs with every field there is, as a project that
        was opened holds them: a pair just made is stored without the fields
        that have their default."""
        from foammesh.db.configurations_schema import surfaceRelation
        from foammesh.support.simple_db.simple_schema import (
            ValidationError, validateData)

        full = {}
        for key, row in relations.items():
            try:
                full[str(key)] = validateData(
                    row, surfaceRelation, fillWithDefault=True)
            except (ValidationError, TypeError, ValueError):
                full[str(key)] = row
        return full

    @staticmethod
    def _shape_option_fingerprint(row: dict) -> dict:
        """DP-7266. The optional numbers a geometry row's entry is written
        from: a cylinder's bore, and the zone point once it is set."""
        found = {}
        try:
            if float(row.get('innerRadius') or 0) > 0:
                found['innerRadius'] = row.get('innerRadius')
        except (TypeError, ValueError):
            pass
        if row.get('zoneInsidePointSet') in (True, 'True', 'true'):
            found['zoneInsidePoint'] = row.get('zoneInsidePoint')
        # DP-7805. A boundary someone stated on a drawn shape is a wall, the
        # one it was given by default is not.
        if (row.get('gType') == 'surface'
                and row.get('shape') in CaseBuilder._CLOSED_PRIMITIVE_SHAPES
                and row.get('surfaceRole') == 'externalBoundary'
                and row.get('intentOrigin') in ('authored', 'imported')):
            found['statedBoundary'] = True
        return found

    def _surface_option_fingerprint(self) -> dict:
        """DP-7266. What `_geometry_dictionary` writes for every surface that
        the user can change: nothing while all of it is at its default."""
        found = dict(self._surface_search_options())
        surface_type = self._tri_surface_type()
        if surface_type != 'triSurface':
            found['type'] = surface_type
        gap = self._gap_width()
        if gap is not None:
            found['gap'] = gap
        return found

    @staticmethod
    def _feature_angles(refinement_surfaces) -> dict:
        """``{row: includedAngle}`` -- the part of the refinement-surface rows
        surfaceFeaturesDict reads (see :meth:`_surface_angle`)."""
        if not isinstance(refinement_surfaces, dict):
            return refinement_surfaces
        return {
            str(key): (row.get('includedAngle')
                       if isinstance(row, dict) else row)
            for key, row in refinement_surfaces.items()}

    def _stage_is_current(self, stage: str, record: dict) -> bool:
        """Whether the recorded run of ``stage`` still matches its inputs."""
        recorded = record.get('input_sha256')
        if stage == 'blockMesh' and not self._same_block_extent(
                record.get('block_extent')):
            return False
        if recorded == self.stage_input_sha256(stage):
            return True
        # Plan 37 UF20. A run recorded before the surfaceFeatures fingerprint
        # was narrowed carries the wide one; unchanged inputs still match it.
        return (stage == 'surfaceFeatures' and
                recorded == self.stage_input_sha256(stage, narrow=False))

    def _block_extent(self) -> list | None:
        """DP-7353. The box the background block is built on, which follows
        the part, or a box of its own whose corners the ``baseGrid`` settings
        do not hold. ``None`` for blocks written by hand, which are settings.

        Kept beside the fingerprint, not in it: a grid recorded before this
        has none, and stays current.
        """
        try:
            if self._authored_background() is not None:
                return None
            box = self._effective_bbox()
            return None if box is None else list(self._bbox_tuple(box))
        except Exception:  # noqa: BLE001 - the writer reports the settings
            return None

    def _same_block_extent(self, recorded) -> bool:
        now = self._block_extent()
        if not recorded or now is None or len(recorded) != len(now):
            return True
        # Bounds read through single precision differ in the seventh digit.
        near = 1e-6 * max(abs(float(value)) for value in (*recorded, *now))
        return all(abs(float(a) - b) <= near for a, b in zip(recorded, now))

    @staticmethod
    def _bbox_tuple(bbox) -> tuple[float, float, float, float, float, float]:
        return (
            float(bbox.xmin), float(bbox.xmax),
            float(bbox.ymin), float(bbox.ymax),
            float(bbox.zmin), float(bbox.zmax),
        )

    def _effective_bbox(self):
        """Honor a selected Hex6 background box for every frontend.

        The desktop traditionally passed the selected actor bounds while
        CLI/API callers supplied only the overall geometry bounds. Reading the
        selected Hex6 from the shared configuration closes that semantic gap.
        """
        selected = self._bounding_hex6_key()
        if selected is None:
            stood_off = self._stood_off_bbox()
            # Plan 37 UF14. A derived block grows to hold the farfield; with
            # none this is the stood-off box, the same object as before.
            enclosing = self.farfield_block(stood_off)
            if enclosing is None:
                return stood_off
            from foammesh.core.geometry import BBox
            return BBox(*enclosing)
        geometry = self._collection_item('geometry', selected)
        try:
            from foammesh.core.geometry import BBox
            p1 = geometry.vector('point1')
            p2 = geometry.vector('point2')
            return BBox(
                min(float(p1[0]), float(p2[0])),
                max(float(p1[0]), float(p2[0])),
                min(float(p1[1]), float(p2[1])),
                max(float(p1[1]), float(p2[1])),
                min(float(p1[2]), float(p2[2])),
                max(float(p1[2]), float(p2[2])))
        except Exception:
            return self.bbox

    def _bounding_hex6_key(self):
        """The bounding Hex6's key, only when it names a ``hex6`` row.

        DP-577 (field audit 0924 snappy-front D4). The block honoured the id
        only for a ``hex6`` row, while the geometry and refinement writers
        skipped any volume with that id whatever its shape: an id pointing at
        a plain ``hex`` refinement box left the block alone and silently
        dropped that box's refinement, and an id naming no row changed
        nothing and said nothing. One rule now serves every site, and an id
        it cannot honour is reported rather than ignored.
        """
        selected = self._v('baseGrid/boundingHex6')
        if selected is None:
            return None
        geometry = self._collection_item('geometry', selected)
        if geometry is not None and self._item_value(geometry, 'shape') == 'hex6':
            return selected
        described = ('names no geometry row' if geometry is None else
                     'names a {0} row, not a hex6'.format(
                         self._item_value(geometry, 'shape', 'non-hex6')))
        self.warn(
            'baseGrid.boundingHex6.unresolved',
            'Bounding hex6 {0} {1}; the background block was derived from the '
            'geometry instead.'.format(selected, described),
            field_id='meshing.base_grid.bounding_hex6', requested=selected)
        return None

    def _stood_off_bbox(self):
        """The derived block: the geometry extent pushed out by the standoff.

        DP-576 (field audit 0924 snappy-front D3). ``baseGrid/standoff`` was
        applied only by the desktop window, through a hidden legacy page's
        cached box, so the facade, the CLI and the recipes wrote a flush block
        from the same saved project. Every frontend now passes the geometry
        extent and the standoff is applied here, once.
        """
        if self.bbox is None:
            return self.bbox
        try:
            standoff = float(self._v('baseGrid/standoff', 0.0) or 0.0)
        except (TypeError, ValueError):
            standoff = 0.0
        if standoff <= 0:
            return self.bbox
        from foammesh.core.geometry import BBox
        from foammesh.core.mesh.sizing import stand_off_bounds
        return BBox(*stand_off_bounds(self._bbox_tuple(self.bbox), standoff))

    # -- Plan 37 UF14: the farfield as the outer boundary ---------------- #

    def _farfield(self):
        """The resolved farfield, or ``None`` when the project has none.

        Plan 37 UF14. The one specification Gmsh also reads
        (``core/mesh/farfield_spec``), resolved around the geometry extent
        this builder was given. A spec that cannot be built, or a primitive
        that does not hold every body with clearance, is refused with the
        dimensions that would -- never clipped or ignored.
        """
        from foammesh.core.mesh import snappy_farfield

        spec = snappy_farfield.active(self.db)
        if spec is None:
            return None
        if spec.sided and (self._bounding_hex6_key() is not None
                           or self._elements('baseGrid/blocks')):
            raise ValueError(
                'the outer domain has a distance for each side, so its box is '
                'the base grid, and this case has a base grid of its own '
                '(a Bounding Hex6, or blocks written by hand). Take that out '
                'on Base grid, or give the outer domain one padding for all '
                'sides')
        try:
            return snappy_farfield.resolve(spec, self.bbox)
        except ValueError as error:
            raise ValueError(str(error)) from None

    def _cut_farfield(self):
        """The farfield snappy cuts the mesh to, or ``None``.

        DP-9111, DP-9379. A box set side by side is not cut: it is the base
        grid, and its sides are the faces of the block.
        """
        farfield = self._farfield()
        return None if farfield is None or farfield.sided else farfield

    def _farfield_boundaries(self) -> list[dict]:
        """The farfield patch, declared the way the block's faces are.

        Plan 37 UF14. It reproduces no imported surface, so without this the
        patch identity join met ``far_field`` as a patch nothing declared and
        called it fabricated. Empty with no farfield (or one that cannot be
        built, which the dictionary writer refuses).
        """
        try:
            farfield = self._cut_farfield()
        except ValueError:
            return []
        if farfield is None:
            return []
        from foammesh.core.mesh import snappy_farfield

        return [{'name': snappy_farfield.PATCH, 'type': 'patch',
                 'group': '', 'role': snappy_farfield.CATEGORY,
                 'naming': 'generated', 'origin': 'farfield',
                 'block_face': f'farfield {farfield.shape}'}]

    def _farfield_edges(self) -> str:
        """DP-8949. The edges file of the outer domain, or ``''``."""
        from foammesh.core.mesh import snappy_farfield

        farfield = self._cut_farfield()
        return ('' if farfield is None
                else snappy_farfield.edges_text(farfield.primitive))

    def _farfield_feature_files(self) -> list:
        """DP-8949. The corners and edges of the outer domain were cut: a
        ``searchableBox`` brings no edges for explicit feature snapping. Level
        0 is the domain's own, so no cell is added there."""
        from foammesh.core.mesh import snappy_farfield

        return ([{'file': f'"{snappy_farfield.EDGES_FILE}"', 'level': 0}]
                if self._farfield_edges() else [])

    def stage_farfield_edges(self, case_dir) -> None:
        """Write the file `_farfield_feature_files` names, or remove it."""
        from foammesh.core.mesh import snappy_farfield

        path = (Path(case_dir) / 'constant' / 'triSurface'
                / snappy_farfield.EDGES_FILE)
        text = self._farfield_edges()
        if not text:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix('.tmp')
        temporary.write_text(text, encoding='utf-8')
        replace_retrying(temporary, path)

    def _farfield_cell(self, bounds) -> float | None:
        """The background cell edge a block of *bounds* would get, quietly.

        The same rule as `_background_cell_counts`, without its warnings,
        because the block is sized from it while the block is being found.
        """
        mode = self._enum_value(self._v('baseGrid/sizingMode', 'counts'))
        spans = [float(bounds[2 * axis + 1]) - float(bounds[2 * axis])
                 for axis in range(3)]
        try:
            if mode == 'target_size':
                stored = self._v('baseGrid/targetCellSize')
                if stored is not None and str(stored).strip() != '':
                    return float(stored)
                from foammesh.core.mesh.sizing import auto_target_cell_size
                return auto_target_cell_size(
                    tuple(self._auto_extent(bounds)), self._size_divisor())
            counts = (self._int('baseGrid/numCellsX', 10),
                      self._int('baseGrid/numCellsY', 10),
                      self._int('baseGrid/numCellsZ', 10))
            return max(span / max(1, int(count))
                       for span, count in zip(spans, counts))
        except (TypeError, ValueError):
            return None

    def _auto_follows_body(self) -> bool:
        """DP-9402. Whether Auto is measured on the box round the bodies and
        not on the block: with an Outer domain the block is the domain, and a
        cell of its diagonal left a building two cells wide. Only where the
        far field can be meshed coarser: a typed box, a fine zone and a
        grading each keep the rule they had."""
        return (self.bbox is not None and self._has_farfield()
                and self._target_mode() and self._typed_target() is None
                and self._fine_zone_method() == fine_zone.NONE
                and self._bounding_hex6_key() is None
                and self._uniform_grading())

    def _auto_extent(self, bounds):
        """The six numbers an Auto size is measured on, for a block *bounds*."""
        if self._auto_follows_body():
            return self._bbox_tuple(self._stood_off_bbox())
        return bounds

    def farfield_block(self, base):
        """*base* grown to hold the farfield, or ``None`` with no farfield.

        Plan 37 UF14. Only a block derived from the geometry grows; the
        clearance is a fraction of the farfield and at least one and a half
        background cells, and the cell depends on the block, so the block is
        found by a few fixed-point steps. Never raises: a farfield that cannot
        be built leaves the block alone, and the dictionary writer says why.

        Plan 37 #7. With a typed target cell size the far field is meshed
        coarser than the target (`farfield_plan`), and the block returned is
        that coarse block, snapped to whole coarse cells.
        """
        plan = self.farfield_plan(base)
        return None if plan is None else plan['block']

    #: Plan 37 #7. The box refined back to the target around the bodies
    #: reaches this fraction of the geometry's largest span past it ...
    NEAR_BODY_MARGIN = 0.25
    #: ... and is written to ``geometry{}`` under this key.
    NEAR_BODY_KEY = 'farfield_near_bodies'
    #: ... or this one when it is the fine zone the user set (Plan 58).
    FINE_ZONE_KEY = 'fine_zone'
    #: The far field keeps at least this many coarse cells across its
    #: smallest span (twice the farfield's own "too coarse" line).
    FARFIELD_MIN_COARSE_ACROSS = 16
    _MAX_FARFIELD_LEVEL = 10

    def _typed_target(self) -> float | None:
        """The target cell size the user typed, or ``None`` (Auto or counts)."""
        mode = self._enum_value(self._v('baseGrid/sizingMode', 'counts'))
        if mode != 'target_size':
            return None
        stored = self._v('baseGrid/targetCellSize')
        if stored is None or str(stored).strip() == '':
            return None
        try:
            target = float(stored)
        except (TypeError, ValueError):
            return None
        return target if math.isfinite(target) and target > 0 else None

    # -- Plan 58: the fine zone ------------------------------------------ #

    def _fine_zone_method(self) -> str:
        return str(self._enum_value(self._v(
            'baseGrid/fineZone/method', fine_zone.NONE)) or fine_zone.NONE)

    def _fine_zone(self):
        """The fine zone this block is written with, or ``None``.

        It places the target cell size, so it applies to a target size only:
        with cell counts, or blocks written by hand, it is not used and said.
        """
        if self._fine_zone_method() == fine_zone.NONE:
            return None
        authored = self._authored_background() is not None
        if authored or not self._target_mode():
            self.warn(
                'base_grid.fine_zone.not_used',
                'the fine zone was not used: '
                + ('the blocks are written by hand' if authored else
                   'the base grid is divided by cell counts; it needs a '
                   'target cell size'),
                field_id='meshing.base_grid.fine_zone.method',
                requested=self._fine_zone_method(), applied=fine_zone.NONE)
            return None
        return fine_zone.read(
            lambda name: self._v(f'baseGrid/fineZone/{name}'),
            None if self.bbox is None else self._bbox_tuple(self.bbox))

    def _fine_target(self, bounds) -> float | None:
        """The target cell size, typed or Auto from *bounds*, without a word.

        Auto is the fine zone's diagonal / 40, not the block's: the zone is
        what the target fills, so a larger domain does not make it coarser.
        """
        zone = self._fine_zone()
        return self._farfield_cell(bounds if zone is None else zone.bounds)

    def _uniform_grading(self) -> bool:
        if self._fine_zone() is not None:
            return True                 # the ratios are not used (Plan 58)
        try:
            return all(
                float(self._v(f'baseGrid/grading/{axis}', 1) or 1) == 1.0
                for axis in 'xyz')
        except (TypeError, ValueError):
            return False

    def farfield_plan(self, base) -> dict | None:
        """How the block holding the farfield is meshed, or ``None``.

        Plan 37 #7. MEASURED: a 0.5 x 0.5 x 0.15 m quadcopter in the default
        farfield (two diagonals of padding) at a typed 20 mm target wrote a
        3.7 m block filled at 20 mm -- 5.9 M background cells -- and
        castellation ran for over 50 minutes before failing. The far field
        needs no target-size cells, so the block is meshed at ``2^k`` times
        the target, the smallest ``k`` whose block holds no more cells than
        the box around the bodies does at the target, and a ``searchableBox``
        refinement region (``inside``, level ``k``) brings the cells around
        the bodies back to exactly the target. Every refinement level the
        user set is raised by ``k`` in the dictionary, so each physical size
        on the bodies is unchanged.

        Only a typed target with uniform grading is coarsened: Auto already
        scales with the block, and counts are the user's own. Plan 58: a fine
        zone the user asked for is written with Auto as well, at the zone and
        the levels they set. Keys: ``block``
        (builder order), ``level`` (``k``), ``cell`` (the block's cell edge),
        ``target``, ``near`` (the box), ``block_cells``, ``near_cells`` (the
        box at the target) and ``uniform_cells`` (the block filled at the
        target -- what was written before).
        """
        if base is None:
            return None
        try:
            farfield = self._farfield()
        except ValueError:
            return None
        if farfield is None:
            return None
        from foammesh.core.mesh import snappy_farfield

        base = tuple(float(value) for value in (
            base.to_tuple() if hasattr(base, 'to_tuple') else base))
        block = snappy_farfield.enclosing_bounds(base, farfield.primitive)
        for _step in range(6):
            grown = snappy_farfield.enclosing_bounds(
                base, farfield.primitive, self._farfield_cell(block))
            if all(abs(a - b) <= 1e-12 * max(1.0, abs(a))
                   for a, b in zip(grown, block)):
                break
            block = grown
        block = tuple(float(f'{value:.12g}') for value in block)
        plan = {'block': block, 'level': 0,
                'cell': self._farfield_cell(block), 'target': None,
                'near': None, 'block_cells': None, 'near_cells': None,
                'uniform_cells': None}
        zone = self._fine_zone()
        if zone is not None:
            target = self._fine_target(block)
            if zone.method == fine_zone.BANDS:
                plan.update(target=target, cell=target, block=tuple(
                    float(f'{value:.12g}') for value in
                    snappy_farfield.enclosing_bounds(
                        base, farfield.primitive, zone.largest(target))))
            else:
                plan.update(self._coarsened(
                    base, block, farfield, target, zone))
            return plan
        target = self._typed_target()
        if target is None and self._auto_follows_body():
            target = self._farfield_cell(block)        # DP-9402
        if target is not None and self._uniform_grading():
            plan.update(self._coarsened(base, block, farfield, target))
        return plan

    @staticmethod
    def _cells_at(bounds, cell) -> int:
        total = 1
        for axis in range(3):
            span = float(bounds[2 * axis + 1]) - float(bounds[2 * axis])
            total *= max(1, math.ceil(span / cell - 1e-9))
        return total

    def _coarsened(self, base, block, farfield, target, zone=None,
                   fixed=False) -> dict:
        """The levels *block* is coarsened by and the box refined back.

        Plan 58: *farfield* is ``None`` for a block that holds no Outer
        domain, *zone* is the fine zone the user set, and *fixed* says the
        block is the user's own Hex6, whose corners stay, as those of an
        Outer domain set side by side do.
        """
        from foammesh.core.mesh import snappy_farfield

        fixed = fixed or (farfield is not None and farfield.sided)
        reach = self.NEAR_BODY_MARGIN * max(
            base[2 * axis + 1] - base[2 * axis] for axis in range(3))
        near = tuple(float(f'{value:.12g}') for axis in range(3)
                     for value in (
                         max(block[2 * axis], base[2 * axis] - reach),
                         min(block[2 * axis + 1], base[2 * axis + 1] + reach)))
        if zone is not None:
            near = tuple(float(f'{value:.12g}') for axis in range(3)
                         for value in (
                             max(block[2 * axis], zone.bounds[2 * axis]),
                             min(block[2 * axis + 1],
                                 zone.bounds[2 * axis + 1])))
            if any(near[2 * axis] >= near[2 * axis + 1] for axis in range(3)):
                raise ValueError(
                    'the fine zone lies outside the base grid; move it, or '
                    'leave From and To blank to follow the geometry')
        near_cells = self._cells_at(near, target)
        uniform_cells = self._cells_at(block, target)

        def snapped(level):
            cell = target * 2 ** level
            raw = block if farfield is None else (
                snappy_farfield.enclosing_bounds(
                    base, farfield.primitive, cell))
            result = []
            for axis in range(3):
                low, high = raw[2 * axis], raw[2 * axis + 1]
                count = max(1, math.ceil((high - low) / cell - 1e-9))
                pad = 0.0 if fixed else (count * cell - (high - low)) / 2.0
                result.extend((low - pad, high if fixed
                               else low - pad + count * cell))
            return tuple(float(f'{value:.12g}') for value in result), cell

        def across(cell):
            if farfield is not None:
                return snappy_farfield.cells_across(farfield.primitive, cell)
            return min(block[2 * axis + 1] - block[2 * axis]
                       for axis in range(3)) / cell

        chosen = 0
        # DP-9433. The box refined back picks cells by their centres: one
        # narrower than a coarse cell may hold none, and nothing is refined.
        narrowest = min(near[2 * axis + 1] - near[2 * axis]
                        for axis in range(3))
        wanted = zone.levels if zone is not None else None
        if wanted:
            chosen = wanted
        for level in (() if wanted else
                      range(1, self._MAX_FARFIELD_LEVEL + 1)):
            if (across(target * 2 ** level)
                    < self.FARFIELD_MIN_COARSE_ACROSS
                    or zone is None and target * 2 ** level >= narrowest):
                break
            chosen = level
            coarse_block, cell = snapped(level)
            if self._cells_at(coarse_block, cell) <= near_cells:
                break
        if chosen == 0:
            return {'target': target, 'near': near, 'near_cells': near_cells,
                    'block_cells': uniform_cells,
                    'uniform_cells': uniform_cells}
        coarse_block, cell = snapped(chosen)
        return {'block': coarse_block, 'level': chosen, 'cell': cell,
                'target': target, 'near': near,
                'counts': None if not fixed else tuple(
                    max(1, math.ceil((block[2 * axis + 1] - block[2 * axis])
                                     / cell - 1e-6)) for axis in range(3)),
                'block_cells': self._cells_at(coarse_block, cell),
                'near_cells': near_cells, 'uniform_cells': uniform_cells}

    def _authored_background(self):
        topology = background_mesh.from_records(
            lambda name: self._elements(f'baseGrid/{name}'),
            scale=self.authored_scale())
        if topology is not None:
            self._say_written_names(
                topology.boundary, 'meshing.base_grid.patches')
        return topology

    def _say_written_names(self, faces, field_id: str) -> None:
        """DP-7810. Which background boundaries the mesh calls otherwise."""
        from foammesh.core.geometry.prepared import written_names_note

        names = [(face.typed, face.name) for face in faces
                 if face.typed and face.typed != face.name]
        if names:
            self.warn('base_grid.boundary_names.written',
                      written_names_note(names), field_id=field_id,
                      requested=', '.join(typed for typed, _name in names),
                      applied=', '.join(name for _typed, name in names),
                      severity='info')

    def authored_scale(self) -> str:
        """The ``scale`` hand-written vertices are written with: the user's.

        Plan 37 #9 follow-up. Vertices typed by hand are typed in whatever
        unit the user chose, and blockMesh's ``scale`` is how OpenFOAM
        converts them (millimetre vertices with ``scale 0.001`` build a block
        in metres). So the stored Scale applies here, exactly as typed, and
        every reader of the authored box (`domain_box`, the drawn box, the
        launch gate, the cell-size helper) multiplies the vertices by it too.
        A value that is not a positive number is said once and written as 1.
        """
        stored = self._v('baseGrid/scale', None)
        text = self._number('baseGrid/scale', 1)
        try:
            value = float(text)
        except (TypeError, ValueError):
            value = None
        if value is None or not math.isfinite(value) or value <= 0:
            self.warn(
                'baseGrid.scale.invalid',
                f'the base-grid Scale {stored} is not a positive number, so '
                f'the hand-written vertices were written at scale 1.',
                field_id='meshing.base_grid.scale',
                requested=str(stored), applied=self.BLOCK_SCALE)
            return self.BLOCK_SCALE
        return text

    #: Plan 37 #9. blockMeshDict's ``scale`` is held at this.
    BLOCK_SCALE = '1'

    def _block_scale(self) -> str:
        """The ``scale`` a derived or Hex6 background block is written with: 1.

        Plan 37 #9. ``baseGrid/scale`` was written as blockMeshDict's
        ``scale``, and blockMesh multiplies every vertex by it -- but the
        vertices are already in metres: the derived block and a bounding
        Hex6 are taken from the geometry, which the import put in metres
        (Geometry > Import unit). The surfaces are never scaled. So any
        other value moved and resized the block off the geometry it meshes.
        MEASURED (OpenFOAM 13 blockMesh): a part at x = 10..11 with scale 2
        got a block at x = 20..22; a target cell of 0.1 m became 0.2 m; a
        0.5 standoff became a 4 m block. A stored value other than 1 -- an
        old project's -- is read, not applied, and said once. Hand-written
        vertices are the exception: `authored_scale` applies the user's.
        """
        stored = self._v('baseGrid/scale', None)
        try:
            requested = (1.0 if stored is None or str(stored).strip() == ''
                         else float(stored))
        except (TypeError, ValueError):
            requested = None
        if requested != 1.0:
            self.warn(
                'baseGrid.scale.held_at_one',
                f'the base-grid Scale {stored} was not applied: the '
                f'background block is written in metres around the geometry, '
                f'which its import unit already put in metres, and a second '
                f'factor would move and resize the block off it. Re-import '
                f'the geometry with the right unit instead. Scale applies '
                f'only to vertices written by hand.',
                field_id='meshing.base_grid.scale',
                requested=str(stored), applied=self.BLOCK_SCALE)
        return self.BLOCK_SCALE

    def _farfield_coarsening(self) -> dict | None:
        """The plan when the block is meshed coarser than the target, else
        ``None``: the far field, or (Plan 58) outside the user's fine zone."""
        zone = self._fine_zone()
        if zone is not None and zone.method == fine_zone.BANDS:
            return None
        if zone is not None:
            plan = self._zoned_block(zone)
            if plan is not None:
                return plan if plan['level'] > 0 else None
        try:
            if (self._authored_background() is not None
                    or self._bounding_hex6_key() is not None):
                return None
        except Exception:  # noqa: BLE001 - an authored set the writer refuses
            return None
        plan = self.farfield_plan(self._stood_off_bbox())
        return plan if plan is not None and plan['level'] > 0 else None

    def _zoned_block(self, zone, b=None, standoff=None) -> dict | None:
        """The coarse plan of a block with no Outer domain, or ``None`` when
        it has one (`farfield_plan` answers that).

        *b* is a derived block before its clearance, as `cubic_bounds` is
        given it; left out, the block is this case's own.
        """
        fixed = b is None and self._bounding_hex6_key() is not None
        if b is None:
            if not fixed and self.farfield_plan(
                    self._stood_off_bbox()) is not None:
                return None
            b = self._effective_bbox()
        if b is None:
            return None
        target = self._fine_target(self._bbox_tuple(b))
        if not fixed:
            b = self._with_default_clearance(b, target, standoff)
        block = self._bbox_tuple(b)
        plan = {'block': block, 'level': 0, 'cell': target}
        plan.update(self._coarsened(
            block, block, None, target, zone, fixed=fixed))
        return plan

    def _banded_axes(self, zone, b=None, standoff=None):
        """The three graded axes of the block (Plan 58), as ``(axes, target)``."""
        fixed = b is None and self._bounding_hex6_key() is not None
        if b is None:
            b = self._effective_bbox()
        farfield = (None if fixed
                    else self.farfield_plan(self._stood_off_bbox()))
        if farfield is not None:
            target = farfield['target']
            fixed = self._sided_farfield()
        else:
            target = self._fine_target(self._bbox_tuple(b))
            if not fixed:
                b = self._with_default_clearance(b, target, standoff)
        return fine_zone.block_bands(
            self._bbox_tuple(b), zone, target, keep_ends=fixed), target

    def _sided_farfield(self) -> bool:
        """Whether the base grid is an Outer domain set side by side."""
        from foammesh.core.mesh import snappy_farfield

        spec = snappy_farfield.active(self.db)
        return spec is not None and spec.sided

    @staticmethod
    def _coarse_counts(plan) -> tuple[int, int, int]:
        block, cell = plan['block'], plan['cell']
        if plan.get('counts'):
            return tuple(plan['counts'])
        return tuple(max(1, int(round(
            (block[2 * axis + 1] - block[2 * axis]) / cell)))
            for axis in range(3))

    def background_plan(self) -> dict:
        """The background this builder writes, counted. Plan 37 #7.

        ``estimate`` is the cells castellation starts from before any surface
        or region refinement: the block, with the box around the bodies
        refined back to the target when the far field is coarsened. Keys as
        `farfield_plan`, plus ``counts`` (per axis; ``None`` for authored
        blocks), ``estimate`` and ``source`` (``blocks``, ``hex6``,
        ``farfield`` or ``geometry``).
        """
        empty = {'level': 0, 'near': None, 'target': self._typed_target(),
                 'near_cells': None}
        authored = self._authored_background()
        if authored is not None:
            cells = sum(block.count(0) * block.count(1) * block.count(2)
                        for block in authored.blocks)
            return dict(empty, source='blocks', block=None, counts=None,
                        cell=None, block_cells=cells, estimate=cells,
                        uniform_cells=cells)
        plan = self._farfield_coarsening()
        zone = self._fine_zone()

        def source():
            if self._bounding_hex6_key() is not None:
                return 'hex6'
            return ('farfield' if self.farfield_plan(self._stood_off_bbox())
                    else 'geometry')

        if plan is not None:
            counts = self._coarse_counts(plan)
            block_cells = counts[0] * counts[1] * counts[2]
            estimate = block_cells + int(round(
                plan['near_cells'] * (1.0 - 1.0 / 8 ** plan['level'])))
            plan.update(source='farfield', counts=counts,
                        block_cells=block_cells, estimate=estimate)
            if zone is not None:
                plan.update(source=source(), method=zone.method)
            return plan
        b, counts = self._derived_block()
        bounds = self._bbox_tuple(b)
        counts = tuple(int(value) for value in counts)
        cells = counts[0] * counts[1] * counts[2]
        if zone is not None and zone.method == fine_zone.BANDS:
            # Plan 58. The levels on the bodies count from the target, the
            # cell of the fine zone; the bands around it are larger.
            axes, target = self._banded_axes(zone)
            return dict(empty, source=source(), block=bounds, counts=counts,
                        method=fine_zone.BANDS, cell=target, target=target,
                        largest=max(axis.largest for axis in axes),
                        block_cells=cells,
                        estimate=cells,
                        uniform_cells=self._cells_at(bounds, target))
        return dict(empty, source=source(), block=bounds, counts=counts,
                    cell=max((bounds[2 * axis + 1] - bounds[2 * axis])
                             / counts[axis] for axis in range(3)),
                    block_cells=cells, estimate=cells, uniform_cells=cells)

    def _farfield_checks(self, farfield, seeds, excludes) -> None:
        """Refuse what the farfield makes certainly wrong; warn of the rest.

        The exact checks only: a seed outside or on the farfield, an authored
        block that does not hold it. A seed inside a body needs the surfaces
        and is the launch preflight's (``snappy_farfield.preflight``).
        """
        from foammesh.core.mesh import snappy_farfield
        from foammesh.core.mesh.domain_box import BLOCKS, HEX6, domain_box

        errors = [finding.message for finding in snappy_farfield.exact_findings(
            farfield, seeds=seeds, excludes=excludes)
            if finding.severity == snappy_farfield.ERROR]
        if errors:
            raise ValueError('; '.join(errors))
        for finding in snappy_farfield.exact_findings(
                farfield, excludes=excludes):
            self.warn(finding.code, finding.message,
                      field_id='meshing.castellation.exclude_points')
        try:
            box = domain_box(self.db, geometry_bounds=(
                None if self.bbox is None else self.bbox.to_tuple()))
        except Exception:  # noqa: BLE001 - no box, no enclosure check
            box = None
        cell = None
        if box is not None:
            cell = self._farfield_cell(box.bounds)
            zone = self._fine_zone()
            if zone is not None:        # Plan 58: the cells out there
                coarse = self._farfield_coarsening()
                cell = self._fine_target(box.bounds)
                if zone.method == fine_zone.BANDS:
                    cell = zone.largest(cell)
                elif coarse is not None:
                    cell = coarse['cell']
            if box.source in (BLOCKS, HEX6):
                problem = snappy_farfield.enclosure_problem(
                    farfield.primitive, box.bounds, cell)
                if problem:
                    raise ValueError(problem)
        if snappy_farfield.cells_across(
                farfield.primitive, cell) < snappy_farfield.FEW_CELLS_ACROSS:
            self.warn(
                snappy_farfield.COARSE,
                f'only {snappy_farfield.cells_across(farfield.primitive, cell):.3g} '
                f'background cells span the farfield {farfield.shape}; the '
                'block grew to hold it, so each cell is larger. Raise the '
                'cell counts or type a target cell size',
                field_id='meshing.base_grid.target_cell_size',
                requested=snappy_farfield.FEW_CELLS_ACROSS)
        note = ('' if farfield.sided
                else snappy_farfield.naming_note(farfield.shape))
        if note:
            self.warn('farfield.one_patch', note,
                      field_id='gmsh.farfield.shape', severity='info')

    def _prepared_groups(self) -> tuple[dict, ...]:
        groups = []
        for surface in self.surfaces:
            for item in surface.get('groups', ()):
                if isinstance(item, str):
                    item = {
                        'patch_uuid': item,
                        'native_token': item,
                        'display_name': item,
                        'solver_name': item,
                        'geometry_id': surface.get('geometry_id'),
                    }
                record = dict(item)
                record.setdefault('geometry_id', surface.get('geometry_id'))
                record.setdefault(
                    'solver_name',
                    record.get('display_name') or record.get('native_token') or
                    record.get('patch_uuid'))
                record.setdefault(
                    'display_name',
                    record.get('solver_name') or record.get('native_token'))
                record['source_region'] = self._source_region(record)
                record['source_regions'] = self._source_regions(record)
                groups.append(record)
        return tuple(groups)

    @classmethod
    def _source_regions(cls, group: dict) -> tuple[str, ...]:
        """Every solid name in the staged STL that this group's faces carry.

        R141. A merged boundary covers several imported sub-surfaces and each
        of them is a separate solid in the staged STL, so snappy needs a
        ``regions`` entry for every one of them. Naming only the first is what
        lost the bore on annulus.stl: merging ``wall_shell`` + ``wall_bore``
        into ``wall`` produced a snappyHexMeshDict whose geometry block listed
        ``inlet``, ``outlet``, ``wall_shell`` and never mentioned
        ``wall_bore`` at all, so snappy auto-named the orphan's 1,080 faces
        ``surface_<uuid>_wall_bore`` and neither the wall_ref (1 2)
        refinement nor the 3 boundary layers attached to that wall reached
        the bore -- half a wall, delivered.

        The name pass runs before the index pass so that a name still always
        wins over an index, which is what ``_source_region`` promised.
        """
        refs = [ref for ref in (group.get('source_refs') or ())
                if isinstance(ref, dict)]
        names = [str(ref['original_name']) for ref in refs
                 if ref.get('original_name')]
        if not names:
            names = [f'face{ref["face_index"]}' for ref in refs
                     if isinstance(ref.get('face_index'), int)
                     and not isinstance(ref.get('face_index'), bool)]
        if not names:
            names = [str(group.get('display_name') or
                         group.get('native_token') or group['solver_name'])]
        return tuple(dict.fromkeys(names))

    @classmethod
    def _source_region(cls, group: dict) -> str:
        """The solid name in the staged STL that this group's faces carry.

        The key of the group's entry in snappy's ``regions`` dictionary, so
        it has to be the name the artifact writer gave the solid. That is
        the record's ``original_name`` where the import recorded one (an
        STL solid, a feature-angle piece, a CAD face imported since the
        name was stamped). A CAD record from before that carries only its
        ``face_index``; the writer named its solid ``face<index>``, which is
        the same number for a single body. Only a record with neither falls
        back to the display name, which was the old behaviour for every
        CAD face and never matched a staged solid.

        One name, because this is also how a group is bound to its
        configuration geometry: a merged group that offered every member's
        name would match two geometry rows and be refused as ambiguous. The
        dictionaries themselves take ``_source_regions``.
        """
        return cls._source_regions(group)[0]

    def _group_geometry_bindings(self) -> dict[str, object]:
        """Resolve stable prepared groups onto legacy configuration entities.

        Names are the primary bridge. A deterministic ordinal fallback is
        permitted only when the cardinalities match exactly; ambiguous or
        orphaned assignments fail before dictionary generation.
        """
        return {name: geometry for name, (_key, geometry)
                in self._group_geometry_binding_rows().items()}

    def _group_geometry_binding_keys(self) -> dict[str, str]:
        """Plan 49 SR4: the geometry row key each prepared group is bound to.

        The same binding as :meth:`_group_geometry_bindings`; the role a
        surface has is stored on its row, so the writer needs the row's key,
        not only the element.
        """
        return {name: str(key) for name, (key, _geometry)
                in self._group_geometry_binding_rows().items()}

    def _group_geometry_binding_rows(self) -> dict[str, tuple]:
        groups = list(self._prepared_groups())
        geometries = [
            (key, value) for key, value in self._elements('geometry').items()
            if self._item_value(value, 'gType') == 'surface']
        by_name = {}
        for key, geometry in geometries:
            by_name.setdefault(
                str(self._item_value(geometry, 'name', '')).casefold(),
                []).append((key, geometry))
        bindings = {}
        used = set()
        unmatched = []
        # DP-661. The import writes the prepared group's patch uuid onto
        # the configuration surface row it made, which is an exact bridge;
        # names (``<file>_surface`` against ``<file>``) often are not.
        by_patch = {}
        for key, geometry in geometries:
            uuid = self._item_value(geometry, 'patchUuid')
            if uuid:
                by_patch.setdefault(str(uuid), []).append((key, geometry))
        for group in groups:
            candidates = [
                pair for pair in by_patch.get(str(group.get('patch_uuid')), ())
                if pair[0] not in used]
            if not candidates:
                names = {
                    str(group.get(name) or '').casefold()
                    for name in ('display_name', 'solver_name',
                                 'source_region')
                    if group.get(name)}
                candidates = [
                    pair for name in names for pair in by_name.get(name, ())
                    if pair[0] not in used]
            unique = {str(pair[0]): pair for pair in candidates}
            if len(unique) == 1:
                key, geometry = next(iter(unique.values()))
                bindings[group['solver_name']] = (key, geometry)
                used.add(key)
            else:
                unmatched.append(group)
        # A drawn shape (a refinement box, a sphere) has no artifact and so
        # no prepared group; it must not spoil the count the ordinal
        # fallback below depends on (DP-661).
        imported = [
            (key, geometry) for key, geometry in geometries
            if (self._item_value(geometry, 'geometryId') or
                self._item_value(geometry, 'shape', 'triSurfaceMesh') in
                (None, 'triSurfaceMesh'))]
        remaining = [pair for pair in imported if pair[0] not in used]
        if unmatched and len(unmatched) == len(remaining):
            for group, (key, geometry) in zip(
                    sorted(unmatched, key=lambda item: item['solver_name']),
                    sorted(remaining, key=lambda item: str(item[0]))):
                bindings[group['solver_name']] = (key, geometry)
                used.add(key)
            unmatched = []
        # An import over the local API writes no row for its surface, so
        # drawn shapes alone are no surface rows to map onto (DP-9128).
        if unmatched and imported:
            raise ValueError(
                'prepared surface groups cannot be mapped unambiguously to '
                'configuration geometry: ' +
                ', '.join(item['solver_name'] for item in unmatched))
        return bindings

    def _surface_groups(self, surface: dict) -> tuple[dict, ...]:
        records = []
        for group in surface.get('groups', ()):
            if isinstance(group, str):
                group = {
                    'patch_uuid': group, 'native_token': group,
                    'display_name': group, 'solver_name': group,
                    'geometry_id': surface.get('geometry_id'),
                }
            item = dict(group)
            item.setdefault('geometry_id', surface.get('geometry_id'))
            item.setdefault(
                'solver_name',
                item.get('display_name') or item.get('native_token') or
                item.get('patch_uuid') or surface['name'])
            item.setdefault('display_name', item['solver_name'])
            item['source_region'] = self._source_region(item)
            item['source_regions'] = self._source_regions(item)
            records.append(item)
        if not records:
            records.append({
                'patch_uuid': surface['name'],
                'native_token': surface['name'],
                'display_name': surface['name'],
                'solver_name': surface['name'],
                'source_region': surface['name'],
                'source_regions': (surface['name'],),
                'geometry_id': surface.get('geometry_id'),
            })
        return tuple(records)

    def _surface_refinement(self, group: dict, bindings: dict):
        geometry = bindings.get(group['solver_name'])
        refinement = self._collection_item(
            'castellation/refinementSurfaces',
            self._item_value(geometry, 'castellationGroup'))
        return geometry, refinement

    def _surface_angle(self, surface: dict) -> float:
        bindings = self._group_geometry_bindings()
        angles = []
        held = {}           # (group name, angle) -> the surfaces it holds
        for group in self._surface_groups(surface):
            _, refinement = self._surface_refinement(group, bindings)
            if refinement is not None:
                angles.append(float(
                    self._item_value(refinement, 'includedAngle', 150.0)))
                held.setdefault(
                    (str(self._item_value(refinement, 'groupName', '') or ''),
                     angles[-1]), []).append(str(group['solver_name']))
        # Plan 40 UXA2. A surface no group names is extracted at the
        # project feature angle, not at a number of its own.
        from foammesh.core.facade.feature_angle import included_angle
        fallback = included_angle(self._v('mesh/featureAngle', 30.0))
        if not angles and not surface.get('groups'):
            angles = [
                float(self._item_value(item, 'includedAngle', fallback))
                for item in self._elements(
                    'castellation/refinementSurfaces').values()]
            # Legacy DB-only cases have one combined surface with no stable
            # group map. Keep their historical inclusive policy; prepared
            # geometry never takes this compatibility branch.
            return max(angles) if angles else fallback
        unique = sorted(set(angles))
        if len(unique) > 1:
            # DP-9045. Named by what the person sees: the surfaces, the
            # groups and the box to change, not the staged file.
            said = '; '.join(
                f'{", ".join(names)} in group "{name}" at {angle:g}'
                for (name, angle), names in held.items())
            raise SurfaceRoleRefusal(
                ', '.join(sorted({n for names in held.values()
                                  for n in names})),
                f'they belong to one body, which takes one Included angle, '
                f'but have {len(unique)}: {said}',
                'On the Refinement page give those groups the same Included '
                'angle.', on_refinement=True)
        return unique[0] if unique else fallback

    def _surface_feature_level(self, surface: dict) -> int:
        bindings = self._group_geometry_bindings()
        levels = []
        for group in self._surface_groups(surface):
            _, refinement = self._surface_refinement(group, bindings)
            if refinement is not None:
                levels.append(int(self._item_value(
                    refinement, 'featureEdgeRefinementLevel', 0)))
        if not levels and not surface.get('groups'):
            return max((
                int(self._item_value(
                    item, 'featureEdgeRefinementLevel', 0))
                for item in self._elements(
                    'castellation/refinementSurfaces').values()),
                default=0)
        unique = sorted(set(levels))
        if len(unique) > 1:
            raise ValueError(
                f'Foundation 13 explicit feature level is per eMesh file; '
                f'split {surface["file"]} into per-group sources or use one '
                f'level (configured: {unique})')
        return unique[0] if unique else 0

    # dicts ----------------------------------------------------------------
    #: DP-587: fewer background cells than this on an axis is warned.
    _FEW_BACKGROUND_CELLS = 3

    #: Plan 50 IP26 (DP-6234). Level-0 cells whose longest edge is more than
    #: this times their shortest are warned about: snappyHexMesh splits each
    #: cell into eight, so the shape stays at every refinement level.
    LEVEL0_ASPECT_LIMIT = 1.2

    def _target_mode(self) -> bool:
        return self._enum_value(
            self._v('baseGrid/sizingMode', 'counts')) == 'target_size'

    def _target_cell_size(self, b) -> float:
        """The target-size mode's base cell: typed, or Auto from *b*."""
        stored = self._v('baseGrid/targetCellSize')
        if stored is None or str(stored).strip() == '':
            target = self._auto_target_cell_size(b)
        else:
            target = float(stored)
        if not math.isfinite(target) or target <= 0:
            raise ValueError('base-grid target cell size must be positive')
        return target

    def _background_cell_counts(self, b, target=None) -> tuple[int, int, int]:
        if self._target_mode():
            if target is None:
                target = self._target_cell_size(b)
            # A box already padded to whole cells divides exactly; the
            # tolerance keeps a rounding error from adding a cell. It is
            # float32's: surface bounds read through VTK put a 0.24 m part
            # at 0.24000000357 m, which is 24 cells of 0.01 m, not 25.
            counts = (
                max(1, math.ceil((float(b.xmax) - float(b.xmin)) / target
                                 - 1e-6)),
                max(1, math.ceil((float(b.ymax) - float(b.ymin)) / target
                                 - 1e-6)),
                max(1, math.ceil((float(b.zmax) - float(b.zmin)) / target
                                 - 1e-6)))
            # DP-587 (field audit 0924 shared-and-harness D-SH-08). The size
            # defaults to 1 m whatever the part, so switching to target size
            # on a 0.3 m elbow wrote one cell across it without a word.
            if min(counts) < self._FEW_BACKGROUND_CELLS:
                self.warn(
                    'base_grid.target_cell_size.coarse',
                    f'the base-grid target cell size {target:g} m gives only '
                    f'{counts[0]} × {counts[1]} × {counts[2]} background '
                    f'cells across the domain; lower Target cell size, or '
                    f'use direct cell counts',
                    field_id='meshing.base_grid.target_cell_size',
                    requested=target, applied=list(counts))
            return counts
        return (self._int('baseGrid/numCellsX', 10),
                self._int('baseGrid/numCellsY', 10),
                self._int('baseGrid/numCellsZ', 10))

    def _derived_block(self):
        """The single block's box and counts, its level-0 cells checked.

        Plan 50 IP26 (SN-7, DP-6234). In target-size mode the block derived
        from the geometry is padded to whole cubic cells of the target, the
        padding split evenly on both sides of each axis so the geometry stays
        centred inside. A bounding hex6 the user typed is written as typed;
        whatever the source, level-0 cells out of shape by more than
        :attr:`LEVEL0_ASPECT_LIMIT` are warned about.
        """
        b = self._effective_bbox()
        zone = self._fine_zone()
        if zone is not None and self._typed_target() is None:
            self._auto_target_cell_size(b)      # say what Auto came to
        if zone is not None and zone.method == fine_zone.BANDS:
            axes, target = self._banded_axes(zone)
            self._check_bands(zone, axes, target)
            from foammesh.core.geometry import BBox
            return (BBox(*(value for axis in axes
                           for value in (axis.low, axis.high))),
                    tuple(axis.cells for axis in axes))
        coarse = self._farfield_coarsening()
        if coarse is not None:
            # Plan 37 #7: already snapped to whole coarse cells.
            if zone is None or self._bounding_hex6_key() is not None:
                return b, self._coarse_counts(coarse)
            from foammesh.core.geometry import BBox
            return BBox(*coarse['block']), self._coarse_counts(coarse)
        if zone is not None:
            self.warn(
                'base_grid.fine_zone.no_room',
                'the fine zone changed nothing: the cells outside it would '
                'be too few to make them larger, so the whole block is '
                'filled at the target cell size. Make the block larger, the '
                'zone smaller, or set Coarser outside by hand',
                field_id='meshing.base_grid.fine_zone.method',
                requested=zone.method, applied=fine_zone.NONE)
        typed_box = self._bounding_hex6_key() is not None
        if self._target_mode():
            fixed = typed_box or self._sided_farfield()
            target = self._target_cell_size(b)
            if not fixed:
                b = self._with_default_clearance(b, target)
            counts = self._background_cell_counts(b, target)
            if not fixed:
                b = self._padded_to_cells(b, counts, target)
        else:
            counts = self._background_cell_counts(b)
        self._check_level0_shape(b, counts, typed_box)
        self._check_graded_farfield(counts)
        return b, counts

    def _check_graded_farfield(self, counts) -> None:
        """DP-7026. Say what a grading ratio costs round an Outer domain.

        MEASURED: a 4.5 m body in a 27 m domain at a 0.1 m target went from
        135,629 to 16,060,240 background cells when the ratio on X was set to
        1.5, because a graded block is never meshed coarser away from the
        bodies, and the only word about it was the aspect ratio.
        """
        if self._typed_target() is None or self._uniform_grading():
            return
        plan = (None if self._bounding_hex6_key() is not None
                else self.farfield_plan(self._stood_off_bbox()))
        if plan is None:
            return
        axes = [axis for axis in 'xyz' if self._number(
            f'baseGrid/grading/{axis}', 1) != '1']
        cells = int(counts[0]) * int(counts[1]) * int(counts[2])
        self.warn(
            'base_grid.grading.fills_the_farfield',
            f'the grading ratio on {", ".join(axes)} keeps the base grid '
            f'from being meshed coarser away from the bodies, so the whole '
            f'block is filled at the target cell size: {cells:,} background '
            f'cells. Set the ratio back to 1, or choose Graded bands, which '
            f'grows the cells away from the bodies',
            field_id=f'meshing.base_grid.grading.{axes[0]}',
            requested=cells)

    def _check_bands(self, zone, axes, target) -> None:
        """Say when a body reaches out of the fine stretch (Plan 58): the
        refinement levels on it then count from larger cells."""
        if self.bbox is None:
            return
        bounds = self._bbox_tuple(self.bbox)
        outside = [name for index, (name, axis) in enumerate(zip('xyz', axes))
                   if bounds[2 * index] < axis.fine[0] - 1e-6 * target
                   or bounds[2 * index + 1] > axis.fine[1] + 1e-6 * target]
        if outside:
            self.warn(
                'base_grid.fine_zone.body_outside',
                f'the geometry reaches out of the fine zone on '
                f'{", ".join(outside)}; there the base cells are larger than '
                f'the target, and so is every size a refinement level gives. '
                f'Widen the zone, or leave From and To blank to follow the '
                f'geometry',
                field_id=f'meshing.base_grid.fine_zone.from.{outside[0]}',
                requested=list(zone.bounds))

    def cubic_bounds(self, b, standoff=None):
        """*b*, a derived block, as :meth:`_derived_block` writes it: in
        target-size mode given its default clearance and padded to whole
        cubic target cells, else unchanged.

        Plan 50 IP26. The one rule for every reader of the derived box
        (``core.mesh.domain_box``: the drawn box and the launch gate), so the
        box they check is the block written. *standoff* is the standoff the
        reader applied to *b*, when it is not the stored one (a page showing
        an unsaved value).
        """
        if not self._target_mode():
            return b
        zone = self._fine_zone()
        if zone is not None:
            from foammesh.core.geometry import BBox
            if zone.method == fine_zone.BANDS:
                axes, _target = self._banded_axes(zone, b, standoff)
                return BBox(*(value for axis in axes
                              for value in (axis.low, axis.high)))
            if self.farfield_plan(self._stood_off_bbox()) is not None:
                return b                # whole coarse cells already
            plan = self._zoned_block(zone, b, standoff)
            if plan is not None and plan['level'] > 0:
                return BBox(*plan['block'])
        if self._sided_farfield():
            return b                    # its limits are the ones typed
        target = self._target_cell_size(b)
        b = self._with_default_clearance(b, target, standoff)
        return self._padded_to_cells(
            b, self._background_cell_counts(b, target), target)

    #: Plan 50 IP26 (DP-6425). How many level-0 cells of clear space a
    #: derived target-size block keeps round closed geometry when the
    #: standoff is left at 0.
    DEFAULT_CLEARANCE_CELLS = 1

    def default_clearance(self, target, standoff=None) -> float:
        """The length the derived block is pushed out by when the standoff is
        left at 0, or 0.0 when none applies.

        Plan 50 IP26 (DP-6425). With standoff 0 the derived block was the
        geometry's bounding box, so the geometry touched the block on every
        side and snappy split each surface there between its own patch and
        the leftover background patch (the flush-box warning). In target-size
        mode the block now keeps :attr:`DEFAULT_CLEARANCE_CELLS` level-0 cell
        (the target) of clear space on every side, before the cubic padding.

        Only round closed geometry. An open surface -- a pipe or duct with
        open ends -- relies on the block faces flush with its ends to close
        the fluid space; pushing them out would join the inside to the
        outside, so a case with any open surface keeps the flush block it
        has always had. A typed standoff above 0, a farfield (which brings
        its own clearance), counts mode, a bounding Hex6 and hand-written
        blocks are all left as they were. The target is computed from the
        geometry's own box, so an Auto cell size is not changed by it.
        """
        if standoff is None:
            try:
                standoff = float(self._v('baseGrid/standoff', 0.0) or 0.0)
            except (TypeError, ValueError):
                standoff = 0.0
        if standoff > 0 or self.db is None:
            return 0.0
        try:
            if not math.isfinite(float(target)) or float(target) <= 0:
                return 0.0
            from foammesh.core.mesh import snappy_farfield
            if snappy_farfield.active(self.db) is not None:
                return 0.0
            if not self._geometry_is_closed():
                return 0.0
        except Exception:  # noqa: BLE001 - the writer reports the record
            return 0.0
        return self.DEFAULT_CLEARANCE_CELLS * float(target)

    def _default_clearance_in_force(self) -> bool:
        """Whether the written block carries :meth:`default_clearance`."""
        try:
            if (not self._target_mode()
                    or self._bounding_hex6_key() is not None
                    or self._authored_background() is not None):
                return False
        except Exception:  # noqa: BLE001 - the writer reports the record
            return False
        return self.default_clearance(1.0) > 0

    def _with_default_clearance(self, b, target, standoff=None):
        margin = self.default_clearance(target, standoff)
        if margin <= 0:
            return b
        from foammesh.core.geometry import BBox

        return BBox(float(b.xmin) - margin, float(b.xmax) + margin,
                    float(b.ymin) - margin, float(b.ymax) + margin,
                    float(b.zmin) - margin, float(b.zmax) + margin)

    def _geometry_is_closed(self) -> bool:
        """Whether every geometry row bounds a closed volume.

        The import makes a volume row of each closed body and leaves an open
        one as bare surface rows (``identifyVolumes``), so a surface row with
        no owning volume -- an open STL or CAD shell, or a plane, disk or
        plate -- is open geometry. ``False`` with no geometry at all.
        """
        rows = self._elements('geometry')
        bodies = 0
        for row in rows.values():
            kind = self._item_value(row, 'gType')
            shape = self._item_value(row, 'shape')
            if kind == 'volume':
                if shape != 'hex6':
                    bodies += 1
                continue
            if self._owning_volume(row) is None:
                return False
        return bodies > 0

    @staticmethod
    def _padded_to_cells(b, counts, target):
        """*b* grown to ``counts * target`` on each axis, centred on itself."""
        from foammesh.core.geometry import BBox

        bounds = []
        for axis, (low, high) in enumerate(((b.xmin, b.xmax),
                                            (b.ymin, b.ymax),
                                            (b.zmin, b.zmax))):
            low, high = float(low), float(high)
            pad = (counts[axis] * target - (high - low)) / 2.0
            if pad <= 1e-6 * target:        # whole cells already (above)
                bounds.extend((low, high))
                continue
            bounds.extend((float(f'{low - pad:.12g}'),
                           float(f'{low - pad + counts[axis] * target:.12g}')))
        return BBox(*bounds)

    def _level0_gradings(self):
        """Each axis's grading spec, or ``None`` when one cannot be read
        (the dictionary writer says why)."""
        zone = self._fine_zone()
        if zone is not None:
            return [background_mesh.GradingSpec(1.0)] * 3
        specs = []
        for axis in 'xyz':
            try:
                specs.append(background_mesh.preset_grading(
                    self._v(f'baseGrid/gradingFine/{axis}', None)
                    or background_mesh.FINE_START,
                    self._number(f'baseGrid/grading/{axis}', 1)))
            except (ValueError, TypeError):
                return None
        return specs

    def _check_level0_shape(self, b, counts, typed_box: bool) -> None:
        """Warn when the level-0 cells are far from cubes (Plan 50 IP26)."""
        from foammesh.core.mesh.face_clearance import axis_faces

        specs = self._level0_gradings()
        if specs is None:
            return
        spans = (float(b.xmax) - float(b.xmin), float(b.ymax) - float(b.ymin),
                 float(b.zmax) - float(b.zmin))
        if min(spans) <= 0:
            return
        widths = []
        for axis in range(3):
            faces = axis_faces(int(counts[axis]), specs[axis])
            edges = [spans[axis] * (faces[i + 1] - faces[i])
                     for i in range(len(faces) - 1)]
            widths.append((min(edges), max(edges)))
        shortest = min(low for low, _high in widths)
        longest = max(high for _low, high in widths)
        if shortest <= 0:
            return
        aspect = longest / shortest
        if aspect <= self.LEVEL0_ASPECT_LIMIT + 1e-9:
            return
        graded = [name for name, (low, high), span
                  in zip('xyz', widths, spans) if high - low > 1e-9 * span]
        if graded:
            cause = (f'the grading on {", ".join(graded)} stretches them; '
                     f'lower the grading ratio, or set the counts so the '
                     f'graded cells stay near cubes')
            field_id = f'meshing.base_grid.grading.{graded[0]}'
        elif typed_box:
            cause = ('the bounding hex6 is written as typed and does not '
                     'divide into cubes at these counts; size the box or the '
                     'cell to suit each other')
            field_id = 'meshing.base_grid.bounding_hex6'
        else:
            # DP-165: one measurement, one precision, one unit.
            sizes = format_group(high for _low, high in widths)
            worst = max(range(3), key=lambda axis: widths[axis][1])
            cause = (f'they are {sizes}; set the cell counts in proportion '
                     f'to the box, or use a target cell size')
            field_id = f'meshing.base_grid.cells.{"xyz"[worst]}'
        self.warn(
            'base_grid.aspect_ratio',
            f'the level-0 background cells are {aspect:.3g} times longer on '
            f'their longest edge than on their shortest, and snappyHexMesh '
            f'keeps that shape at every refinement level: {cause}.',
            field_id=field_id, requested=[int(item) for item in counts],
            applied=round(aspect, 3))

    def _size_divisor(self) -> float:
        """Plan 40 UXA1: the divisor the Mesh size choice gives an Auto cell."""
        from foammesh.core.sizing import diagonal_divisor

        try:
            return diagonal_divisor(self._v('mesh/sizePreset'))
        except Exception:                                   # noqa: BLE001
            return diagonal_divisor(None)

    def _has_farfield(self) -> bool:
        from foammesh.core.mesh import snappy_farfield

        try:
            return snappy_farfield.active(self.db) is not None
        except Exception:                                   # noqa: BLE001
            return True         # refused where it is written

    def _auto_target_cell_size(self, b) -> float:
        """The base cell an unset ("Auto") target size stands for (DP-669).

        The block's bounding-box diagonal / 40, the rule the Gmsh global size
        follows (DP-614), and said with the number so the manifest shows what
        "Auto" came to.
        """
        from foammesh.core.mesh.sizing import auto_target_cell_size

        divisor = self._size_divisor()
        zone = self._fine_zone()
        size = auto_target_cell_size(
            self._auto_extent((b.xmin, b.xmax, b.ymin, b.ymax,
                               b.zmin, b.zmax))
            if zone is None else zone.bounds, divisor)
        if size is None:
            raise ValueError(
                'base-grid target cell size is Auto, and the background '
                'block has no extent to derive it from; type a target cell '
                'size')
        source = 'background block' if zone is None else 'fine zone'
        if self._auto_follows_body():
            source = 'box round the bodies'
        rule = f'the {source} diagonal (/ {divisor:g})'
        if zone is None and not self._has_farfield():
            fits = body_bore.largest_cell(                  # DP-8967
                self.db, (b.xmin, b.xmax, b.ymin, b.ymax, b.zmin, b.zmax),
                size, self._bounding_hex6_key() is None)
            if fits is not None:
                size = fits
                rule = (f'the width of the body, for {body_bore.CELLS_ACROSS} '
                        'cells across it in a base grid of at most '
                        f'{body_bore.MOST_CELLS:,} cells')
        self.warn(
            'base_grid.target_cell_size.auto',
            f'target cell size {size:.4g} m derived from {rule}; type a size '
            f'to override it',
            field_id='meshing.base_grid.target_cell_size',
            requested='Auto', applied=size, severity='info')
        return size

    def _derived_background_patches(self) -> tuple:
        """The six faces of the derived box, and who owns each name.

        Plan 31 CP-07 item 3. ``xMin``..``zMax`` are labels this product
        invented for a box it derived from the geometry's bounding box. A user
        may now name a face and say what it is for; when they have not, the
        record says so, so nothing downstream can present a generated label as
        an intended inlet, outlet or wall.
        """
        typed = {label: str(self._v(f'baseGrid/boundaryNames/{label}', '')
                            or '').strip() for label, _faces in BOUNDARY_FACES}
        farfield = self._farfield()
        if farfield is not None and farfield.sided:
            return self._outer_side_patches(farfield, typed)
        patches = []
        words = background_mesh.written_names(
            name or label for label, name in typed.items())
        for label, faces in BOUNDARY_FACES:
            authored_name = typed[label]
            role = str(self._enum_value(
                self._v(f'baseGrid/boundaryCategories/{label}',
                        'unclassified')) or 'unclassified')
            if role == 'unclassified':
                role = ''
            if role and not authored_name:
                raise ValueError(
                    f'Give the background face {label} a name: it is '
                    f'{"an" if role[0] in "aeio" else "a"} {role}.')
            patches.append(background_mesh.BoundaryFace(
                name=words[authored_name or label], typed=authored_name,
                patch_type=str(self._enum_value(
                    self._v(f'baseGrid/boundaryTypes/{label}', 'patch'))),
                faces=(tuple(int(item) for item in faces.strip('()').split()),),
                group=BACKGROUND_PATCH_GROUP,
                role=role,
                authored=bool(authored_name),
                origin_label=label))
        self._say_written_names(
            patches, 'meshing.base_grid.boundary_names.x_min')
        return tuple(patches)

    def _sides_on_the_model(self) -> list:
        """``[axis, coordinate]`` of each side of the outer domain at
        distance 0: a surface lying there has no faces in the mesh."""
        from foammesh.core.mesh import farfield_spec
        try:
            farfield = self._farfield()
        except ValueError:
            return []
        if farfield is None or not farfield.sided:
            return []
        rows = farfield.primitive['sides'].values()
        return [[axis, value] for (axis, value), row in zip(
            farfield_spec.primitives().planes(farfield.primitive), rows)
            if row['distance'] == 0]

    #: What a side of the outer domain is written as; any other is ``patch``.
    _SIDE_PATCH_TYPES = {'wall': 'wall', 'symmetry': 'symmetry'}

    def _outer_side_patches(self, farfield, typed) -> tuple:
        """The six faces of the block as the sides of the outer domain.

        DP-9111. The sides have the names and the types given on Geometry;
        those of the base grid are said not to be used.
        """
        sides = farfield.primitive['sides']
        taken = {str(group.get('solver_name')) for group
                 in self._prepared_groups()} & {
                     row['name'] for row in sides.values()}
        if taken:
            raise ValueError(
                'the outer domain has a side called '
                f'{", ".join(sorted(taken))}, and so has the model; give the '
                'side another name')
        if any(typed.values()):
            self.warn(
                'farfield.sides.base_grid_names',
                'the names of the base grid faces were not used: the sides of '
                'the outer domain have names of their own',
                field_id='meshing.base_grid.boundary_names.x_min',
                requested=', '.join(name for name in typed.values() if name),
                applied=', '.join(row['name'] for row in sides.values()),
                severity='info')
        given = {label: name for label, _distance, name, _kind
                 in farfield.spec.sides if name}
        patches = tuple(background_mesh.BoundaryFace(
            name=sides[label]['name'], typed=given.get(label, ''),
            patch_type=self._SIDE_PATCH_TYPES.get(
                sides[label]['type'], 'patch'),
            faces=(tuple(int(item) for item in faces.strip('()').split()),),
            group=BACKGROUND_PATCH_GROUP,
            role=('' if sides[label]['type'] == 'patch'
                  else sides[label]['type']),
            authored=label in given, origin_label=label)
            for label, faces in BOUNDARY_FACES)
        self._say_written_names(
            patches, 'gmsh.describe_geometry.sides.x_min.name')
        return patches

    def background_topology(self):
        """The background domain as a validated topology.

        Authored blocks win; a project that has none gets the single derived
        box this has always written, with the same numbers rendered the same
        way, so its dictionary is byte-identical.
        """
        authored = self._authored_background()
        if authored is None:
            scale = self._block_scale()
            # Plan 37 #7. A coarsened far field is written at its coarse
            # cell; the box around the bodies is refined back to the target.
            # Plan 50 IP26: a target-size block is padded to whole cubes.
            b, (nx, ny, nz) = self._derived_block()
            # The background block used to be written with these three things
            # hard-coded: unit scale, uniform grading, and every face a plain
            # patch. Grading and the faces are controls, and each still
            # defaults to what was hard-coded, so a project that never opens
            # the page writes the same file it wrote before. The scale of
            # this derived block is 1 again (Plan 37 #9, `_block_scale`).
            # Plan 37 UF12: the ratio is the largest cell over the smallest
            # and the side is chosen beside it. Start (and every ratio of
            # one) writes the ratio exactly as typed, so the default is
            # the byte it always was.
            zone = self._fine_zone()
            grading = '1 1 1' if zone is not None else ' '.join(
                background_mesh.preset_text(
                    self._v(f'baseGrid/gradingFine/{axis}', None)
                    or background_mesh.FINE_START,
                    self._number(f'baseGrid/grading/{axis}', 1))
                for axis in 'xyz')
            if zone is not None and zone.method == fine_zone.BANDS:
                grading = ' '.join(
                    axis.grading() for axis in self._banded_axes(zone)[0])
            authored = background_mesh.single_block(
                [[b.xmin, b.ymin, b.zmin], [b.xmax, b.ymin, b.zmin],
                 [b.xmax, b.ymax, b.zmin], [b.xmin, b.ymax, b.zmin],
                 [b.xmin, b.ymin, b.zmax], [b.xmax, b.ymin, b.zmax],
                 [b.xmax, b.ymax, b.zmax], [b.xmin, b.ymax, b.zmax]],
                (nx, ny, nz), grading, self._derived_background_patches(),
                scale)
        return authored.validate()

    def background_boundaries(self) -> tuple[dict, ...]:
        """Every background patch, its declared role, and who named it."""
        try:
            return self.background_topology().ownership()
        except (ValueError, background_mesh.BackgroundMeshError):
            return ()

    def block_mesh_dict(self) -> str:
        # Foundation v13 uses ``scale``. ``convertToMeters`` is retained by
        # other distributions but is not emitted by the v13 writer.
        #
        # R106. The six faces of the background block used to reach the
        # delivered `constant/polyMesh/boundary` as bare `xMin`..`zMax`
        # entries belonging to nothing: the app's own patch-identity check
        # called them "fabricated" and downgraded the whole report, and a user
        # handed the mesh saw a boundary with no owner. Each face now carries
        # the same `patchInfo` shape snappy writes for a meshed surface -- a
        # type and an `inGroups` owner -- so the background domain owns them
        # by name and a solver can address all six at once as `background`.
        topology = self.background_topology()
        # DP-9107. blockMesh builds an `empty` or `wedge` face and
        # castellation then stops. Said, not refused: the base grid alone is
        # a two-dimensional or wedge mesh a person may want.
        for face in topology.boundary:
            if face.patch_type in self._MESH_CONSTRAINED_PATCH_TYPES:
                self.warn(
                    'blockmesh.patch.flat',
                    f'the background patch {face.name} is of type '
                    f'{humanise_option(face.patch_type)}: the base grid is built with '
                    'it, but Refinement and Snap cannot run on it, since '
                    'they build a three-dimensional mesh',
                    field_id='blockMesh/boundary')
                break
        return format_dictionary_file('blockMeshDict', topology.render())

    def _number(self, path, default):
        """A stored number, rendered the way it was typed.

        Values live in the database as strings, so ``0.001`` must not come back
        as ``0.001000000001`` through a float round trip; but an integer-valued
        float should still print as ``1`` rather than ``1.0``, or every default
        dictionary changes the day these controls arrive.
        """
        raw = self._v(path, None)
        if raw is None or str(raw).strip() == '':
            raw = default
        text = str(raw).strip()
        try:
            value = float(text)
        except (TypeError, ValueError):
            return text
        return str(int(value)) if value == int(value) else text

    def surface_features_dict(self) -> str:
        # includedAngle selects edges whose adjacent faces meet at LESS than
        # this angle (v13 semantics; standard 150). It is NOT the snappy
        # resolveFeatureAngle, which is a castellation deviation control —
        # reusing that value (30) extracts zero edges from typical geometry
        # (verified live on v13 with a cube: 30 -> 0 edges, 150 -> 12 edges).
        # Foundation 13 accepts multiple named extraction entries, each with
        # an independent surface list and includedAngle.
        d = {
            item['name']: {
                'surfaces': [f'"{item["file"]}"'],
                'includedAngle': self._surface_angle(item),
            }
            for item in self.surfaces
        }
        # Plan 37 #2(a). Solids of one staged surface that want different
        # feature levels are extracted from their own piece as well, so each
        # gets an eMesh -- and a level -- of its own (see `_feature_pieces`).
        for item in self.surfaces:
            for piece in self._feature_pieces(item):
                d[piece['name']] = {
                    'surfaces': [f'"{piece["file"]}"'],
                    'includedAngle': d[item['name']]['includedAngle'],
                }
        # C31-08. A span refinement region reads
        # `<surface>.closeness.internalPointCloseness` MUST_READ, and this
        # utility is the only thing that writes it. The names line up because
        # `surfaceFeatures` builds the field from its own dictionary key
        # (`sFeatFileName + ".closeness"`, surfaceFeatures.C:474-482) and
        # snappy looks it up under the geometry{} entry name -- which is the
        # same string, the staged file stem, in both dictionaries.
        for name, mode in self._span_closeness_surfaces().items():
            if name in self._whole_files():
                d[name] = {'surfaces': [f'"{name}.stl"'],
                           'includedAngle': 0}
            entry = d.get(name)
            if entry is None:
                continue
            entry.setdefault('closeness', {})['pointCloseness'] = True
            self.warn(
                'refinement.region.span_closeness',
                f'{name} is refined by {mode}, so Feature edges is asked '
                f'for its point-closeness field as well as its feature edges; '
                f'snappyHexMesh reads that field before it starts and stops '
                f'if it is missing',
                field_id='castellation/refinementVolumes',
                requested=mode, applied='closeness/pointCloseness',
                severity='info')
        self._apply_surface_feature_options(d)
        return format_dictionary_file('surfaceFeaturesDict', d)

    def _apply_surface_feature_options(self, d: dict) -> None:
        """Add the rest of v13's surfaceFeatures keys to every surface entry.

        Plan 31 (``surface_features.rest``). This dictionary carried two keys
        per surface -- the file and the included angle -- and the utility
        reads a dozen more. The ones that matter here are the filters: a
        tessellation with open or non-manifold edges hands snappyHexMesh a
        feature set full of edges that are not features, and there was no way
        to say so.

        The utility reads these per named extraction entry (it iterates the
        sub-dictionaries when the top level has no ``surfaces`` key,
        surfaceFeatures.C:741-761), so they go on each entry rather than at
        the top level, where they would be silently ignored.

        Nothing is written unless it differs from the utility's own default,
        which is what keeps every existing case's dictionary byte-identical.
        """
        if not d:
            return

        def flag(key: str, default: bool) -> bool:
            raw = self._v(f'surfaceFeatures/{key}', default)
            if isinstance(raw, str):
                return raw.strip().lower() in ('true', '1', 'yes', 'on')
            return bool(raw)

        def number(key: str, default: float) -> float:
            try:
                return float(self._v(f'surfaceFeatures/{key}', default))
            except (TypeError, ValueError):
                return float(default)

        shared: dict = {}
        if flag('geometricTestOnly', False):
            shared['geometricTestOnly'] = True

        trim = {}
        min_length = number('trimMinLength', 0)
        min_elements = int(number('trimMinElements', 0))
        if min_length > 0:
            trim['minLen'] = min_length
        if min_elements > 0:
            trim['minElem'] = min_elements
        if trim:
            shared['trimFeatures'] = trim

        # Plan 37 UF19. v13 applies the box, then the edge switches, then
        # the plane (surfaceFeatures.C:245-321); the entry lists them in that
        # order so the dictionary reads the way the utility runs.
        subset = {}
        box = self._surface_feature_subset_box()
        if box is not None:
            subset[box[0]] = box[1]
        if not flag('keepNonManifoldEdges', True):
            subset['nonManifoldEdges'] = False
        if not flag('keepOpenEdges', True):
            subset['openEdges'] = False
        plane = self._surface_feature_subset_plane()
        if plane is not None:
            subset['plane'] = plane
        if subset:
            shared['subsetFeatures'] = subset

        closeness = {}
        if flag('faceCloseness', False):
            closeness['faceCloseness'] = True
        internal = number('internalAngleTolerance', 80)
        external = number('externalAngleTolerance', 80)
        if abs(internal - 80) > 1e-9:
            closeness['internalAngleTolerance'] = internal
        if abs(external - 80) > 1e-9:
            closeness['externalAngleTolerance'] = external

        if flag('featureProximity', False):
            # MUST_READ once the switch is on (surfaceFeatures.C:617): the
            # utility aborts on the missing key rather than choosing a
            # distance, so the pair is written together or not at all.
            shared['featureProximity'] = True
            shared['maxFeatureProximity'] = number('maxFeatureProximity', 1)

        verbose = flag('verboseObj', False)
        if flag('writeObj', False):
            shared['writeObj'] = True
            if verbose:
                shared['verboseObj'] = True
        elif verbose:
            self.warn(
                'surfaceFeatures.verboseObj.orphan',
                'verbose OBJ output was requested without OBJ output, and '
                'OpenFOAM only writes the verbose files alongside the '
                'plain ones, so nothing extra would be written; the key was '
                'left out',
                field_id='surfaceFeatures/verboseObj',
                requested='true', applied='(no obj output)',
                severity='info')
        if flag('writeVtk', False):
            shared['writeVTK'] = True

        for entry in d.values():
            entry.update(shared)
            if closeness:
                entry.setdefault('closeness', {}).update(closeness)

        added = self._added_features_name()
        if added is not None:
            first, entry = next(iter(d.items()))
            # DP-1057: v13 loads constant/extendedFeatureEdgeMesh/<name>
            # verbatim; it appends no extension, so the name is the file's.
            entry['addFeatures'] = {
                'name': f'{added}.extendedFeatureEdgeMesh'}
            if len(d) > 1:
                self.warn(
                    'surfaceFeatures.addFeatures.first_surface',
                    f'the added feature edges join the feature set of '
                    f'{first} only: OpenFOAM adds them per extraction '
                    f'entry, and adding them to every surface would snap '
                    f'each one to the same extra edges',
                    field_id='surfaceFeatures/addFeaturesFile',
                    requested=str(self._v('surfaceFeatures/addFeaturesFile',
                                          '')),
                    applied=first, severity='info')

    # -- Plan 37 UF19: subsetFeatures box/plane and addFeatures ---------------

    #: The prefix of an added feature file's copy in
    #: ``constant/extendedFeatureEdgeMesh``. surfaceFeatures writes its own
    #: output there as ``<surface>.extendedFeatureEdgeMesh``; a user file
    #: under that name would be overwritten by the first run and then added
    #: to itself by the second, doubling every edge.
    ADDED_FEATURES_PREFIX = 'foammeshAdded_'

    @staticmethod
    def _foam_number(value: float) -> str:
        return str(int(value)) if float(value).is_integer() else repr(value)

    def _surface_feature_vector(self, key: str, default) -> tuple:
        values = []
        for axis, fallback in zip('xyz', default):
            raw = self._v(f'surfaceFeatures/{key}/{axis}', fallback)
            try:
                number = float(str(raw).strip())
            except (TypeError, ValueError):
                raise ValueError(
                    f'Feature edges: {_words(key)} {axis} is {raw!r}, which is not '
                    f'a number') from None
            if not math.isfinite(number):
                raise ValueError(
                    f'Feature edges: {_words(key)} {axis} is {raw!r}, which is not '
                    f'a finite number')
            values.append(number)
        return tuple(values)

    def _vector_text(self, vector) -> str:
        return '(' + ' '.join(self._foam_number(v) for v in vector) + ')'

    def _surface_feature_subset_box(self):
        """``(key, '(min) (max)')`` for the chosen box, or ``None``.

        MEASURED on v13 (unit cube, includedAngle 150): an inverted box exits
        0 having kept zero of twelve edges. That is refused here. A flat box
        is legal -- it keeps the edges whose midpoints lie on it -- and is
        warned about, because it is far more often a typo than a choice.
        """
        kind = str(self._enum_value(
            self._v('surfaceFeatures/subsetBox', 'none')) or 'none')
        if kind not in ('insideBox', 'outsideBox'):
            return None
        low = self._surface_feature_vector('subsetBoxMin', (0, 0, 0))
        high = self._surface_feature_vector('subsetBoxMax', (1, 1, 1))
        inverted = [axis for axis, a, b in zip('xyz', low, high) if a > b]
        if inverted:
            raise ValueError(
                f'Feature edges: the {_words(kind)} is inverted in '
                f'{", ".join(inverted)}: its minimum is above its maximum, '
                f'and OpenFOAM 13 would keep no feature edges at all without '
                f'saying so')
        text = f'{self._vector_text(low)} {self._vector_text(high)}'
        flat = [axis for axis, a, b in zip('xyz', low, high) if a == b]
        if flat:
            self.warn(
                'surfaceFeatures.subset.flat_box',
                f'Feature edges: the {_words(kind)} has no thickness in '
                f'{", ".join(flat)}, so it keeps only the edges whose '
                f'midpoints lie exactly on it',
                field_id='surfaceFeatures/subsetBoxMax',
                requested=text, applied=text, severity='warning')
        return kind, text

    def _surface_feature_subset_plane(self):
        """The ``plane`` sub-dictionary, or ``None`` when it is off.

        MEASURED on v13: a zero normal is a FATAL IO ERROR "Plane normal has
        zero length" -- refused here, before a run is started.
        """
        raw = self._v('surfaceFeatures/subsetPlane', False)
        on = (raw.strip().lower() in ('true', '1', 'yes', 'on')
              if isinstance(raw, str) else bool(raw))
        if not on:
            return None
        point = self._surface_feature_vector('subsetPlanePoint', (0, 0, 0))
        normal = self._surface_feature_vector('subsetPlaneNormal', (1, 0, 0))
        if math.sqrt(sum(n * n for n in normal)) < 1e-300:
            raise ValueError(
                'Feature edges: the subset plane normal has zero length; '
                'OpenFOAM 13 stops with a fatal error on it')
        return {'planeType': 'pointAndNormal',
                'point': self._vector_text(point),
                'normal': self._vector_text(normal)}

    def _added_features_source(self):
        """``(path, content)`` of the added feature file, or ``None``.

        MEASURED on v13: addFeatures reads the object MUST_READ from
        ``constant/extendedFeatureEdgeMesh`` -- a missing file is a fatal
        "cannot find file" -- and only as an ``extendedFeatureEdgeMesh``; a
        ``featureEdgeMesh`` (.eMesh) there fails with "Attempt to get back
        from bad stream". Both are refused here with the file named.
        """
        text = str(self._v('surfaceFeatures/addFeaturesFile', '') or '').strip()
        if not text:
            return None
        path = Path(text).expanduser()
        if not path.is_absolute():
            if self.case_dir is None:
                raise ValueError(
                    f'the added feature file {text} is a relative path and '
                    f'there is no case to resolve it against')
            path = Path(self.case_dir) / path
        if not path.is_file():
            raise ValueError(
                f'the added feature file {path} does not exist; feature '
                f'extraction cannot run until it is restored or the setting '
                f'is cleared')
        content = path.read_bytes()
        if path.suffix == '.gz':
            import gzip
            try:
                content = gzip.decompress(content)
            except OSError as error:
                raise ValueError(
                    f'the added feature file {path} is not a readable gzip '
                    f'file: {error}') from None
        header = content[:4096].decode('latin-1')
        match = re.search(r'\bclass\s+(\w+)\s*;', header)
        found = match.group(1) if match else None
        if found != 'extendedFeatureEdgeMesh':
            what = f'a {found}' if found else 'not an OpenFOAM object'
            raise ValueError(
                f'the added feature file {path} is {what}, not an '
                f'extendedFeatureEdgeMesh; OpenFOAM 13 reads only that class '
                f'(a .eMesh featureEdgeMesh fails with "Attempt to get back '
                f'from bad stream")')
        return path, content

    def _added_features_name(self):
        """The case copy's object name: prefix, file stem, content hash.

        The hash is in the name so a changed file is a changed dictionary, and
        the extraction fingerprint changes with the file's content.
        """
        source = self._added_features_source()
        if source is None:
            return None
        path, content = source
        stem = path.name
        for suffix in ('.gz', '.extendedFeatureEdgeMesh'):
            if stem.endswith(suffix):
                stem = stem[:-len(suffix)]
        stem = re.sub(r'[^A-Za-z0-9_]', '_', stem) or 'features'
        digest = hashlib.sha256(content).hexdigest()[:12]
        return f'{self.ADDED_FEATURES_PREFIX}{stem}_{digest}'

    def stage_added_features(self, case_dir) -> Path | None:
        """Copy the added feature file into the case that reads it.

        The copy is the case-owned input: the run reads
        ``constant/extendedFeatureEdgeMesh/<name>.extendedFeatureEdgeMesh``,
        never the user's original. Copies of earlier contents are removed so
        the directory holds exactly what the dictionary names.
        """
        case_dir = Path(case_dir)
        self.case_dir = case_dir
        directory = case_dir / 'constant' / 'extendedFeatureEdgeMesh'
        name = self._added_features_name()
        keep = f'{name}.extendedFeatureEdgeMesh' if name else None
        if directory.is_dir():
            for old in directory.glob(
                    f'{self.ADDED_FEATURES_PREFIX}*.extendedFeatureEdgeMesh'):
                if old.name != keep:
                    old.unlink()
        if name is None:
            return None
        _path, content = self._added_features_source()
        directory.mkdir(parents=True, exist_ok=True)
        destination = directory / keep
        temporary = directory / f'{keep}.tmp'
        temporary.write_bytes(content)
        replace_retrying(temporary, destination)
        return destination

    def _surface_feature_option_fingerprint(self) -> dict:
        """The options surfaceFeaturesDict carries, as the writer renders
        them, for the extraction fingerprint (DP-1056).

        Rendered against a stand-in entry, so it holds exactly what the writer
        would emit. Warnings raised on the way are the writer's to report, not
        the fingerprint's. An invalid setting fingerprints as its error, so it
        reads stale instead of throwing on every page refresh.
        """
        warnings = list(self.warnings)
        probe: dict = {'_': {}}
        try:
            self._apply_surface_feature_options(probe)
            options = probe['_']
        except (ValueError, OSError) as error:
            options = {'invalid': str(error)}
        finally:
            self.warnings[:] = warnings
        return options

    #: The quality thresholds both dictionaries carry, in the order
    #: OpenFOAM 13 lists them.
    #:
    #: Plan 37 UF15. ``minFaceFlatness`` is last and optional: it has no
    #: shipped value, so ``mesh_quality_controls`` drops it while it is unset
    #: and the block is the one every existing project already wrote.
    QUALITY_KEYS = (
        'maxNonOrtho', 'maxBoundarySkewness', 'maxInternalSkewness',
        'maxConcave', 'minVol', 'minTetQuality', 'minVolCollapseRatio',
        'minArea', 'minTwist', 'minDeterminant', 'minFaceWeight',
        'minVolRatio', 'nSmoothScale', 'errorReduction', 'minFaceFlatness',
    )

    def _quality_controls(self) -> dict:
        """The mesh-quality thresholds, for whichever dictionary wants them.

        Plan 31 (``checkmesh.thresholds_and_region``). This used to be inline
        in :meth:`snappy_hex_mesh_dict` and so was reachable only by the
        mesher. ``checkMesh -meshQuality`` reads the very same keys from
        ``system/meshQualityDict``, and the point of that flag is to judge the
        finished mesh against the limits the mesher was given -- which means
        one source, not a second copy that can drift.
        """
        overrides = {
            key: self._v(f'meshQuality/{key}') for key in self.QUALITY_KEYS}
        quality = mesh_quality_controls(self.target, overrides)
        # The relaxed block takes the same thresholds as the strict one, and
        # layer addition falls back to it after nRelaxedIter. Only maxNonOrtho
        # has ever been written; the rest appear only once someone sets them,
        # so an existing case keeps the mesh it had.
        quality['relaxed'] = {
            'maxNonOrtho': self._v(
                'meshQuality/relaxed/maxNonOrtho',
                quality['relaxed'].get('maxNonOrtho', 75))}
        self._add_optional(
            quality['relaxed'], 'meshQuality/relaxed',
            tuple(key for key in self.QUALITY_KEYS
                  if key not in ('maxNonOrtho', 'nSmoothScale',
                                 'errorReduction')))
        self._hold_split_zone_faces(quality)
        self._hold_skewness_at_the_body_cell(quality)
        return quality

    #: DP-6678. checkMesh's limit on a boundary face's skewness.
    SPLIT_ZONE_BOUNDARY_SKEWNESS = 4.0

    def _splits_a_zone_interface(self) -> bool:
        """Does this case hold a cell-zone interface the export splits into
        a pair of patches (a non-conformal one)? ``False`` for every case
        with no cell-zone body, at the cost of one look at the volumes."""
        found = self.__dict__.get('_splits_zone_interface')
        if found is None:
            found = False
            try:
                from foammesh.core.geometry.zone_bodies import (
                    has_zone_volume, zone_interfaces)

                data = getattr(self.db, 'data', None)
                document = data() if callable(data) else None
                if has_zone_volume(document):
                    found = any(item.split for item in zone_interfaces(
                        document, getattr(self, 'case_dir', None)))
            except Exception:  # noqa: BLE001 - written as any other case
                found = False
            self.__dict__['_splits_zone_interface'] = found
        return found

    def _hold_split_zone_faces(self, quality: dict) -> None:
        """DP-6678. Hold the faces of a split cell-zone interface to the
        limit checkMesh will judge them by.

        The faces are internal in the mesh and boundary faces in the
        exported case (two plain patches, coupled), where checkMesh judges
        them by the boundary measure, limit 4. snappyHexMesh keeps a zone's
        faces as baffles while it snaps, so ``maxBoundarySkewness`` is what
        holds them, and its shipped 20 let rim faces of a rotating zone
        through (measured on the rotor fixture: 5.82 on three faces after
        the split, 3.94 with the limit at 4, the same cells). Only a case
        with such an interface is written differently; a stricter value the
        project sets is kept, and the substitution is reported.
        """
        if not self._splits_a_zone_interface():
            return
        limit = self.SPLIT_ZONE_BOUNDARY_SKEWNESS
        for block, field in (
                (quality, 'quality.thresholds.max_boundary_skewness'),
                (quality.get('relaxed'),
                 'quality.thresholds.relaxed.max_boundary_skewness')):
            if not isinstance(block, dict):
                continue
            asked = block.get('maxBoundarySkewness')
            if asked is None and block is not quality:
                continue
            try:
                value = float(asked)
            except (TypeError, ValueError):
                value = None
            if value is not None and 0 < value <= limit:
                continue
            block['maxBoundarySkewness'] = '4'
            self.warn(
                'meshQuality.maxBoundarySkewness.split_zone_interface',
                'The case has a cell-zone interface that the export splits '
                'into a pair of patches, so its faces become boundary faces '
                'and checkMesh judges them by the boundary skewness limit '
                '(4). maxBoundarySkewness is written as 4 for this case.',
                field_id=field, requested=asked, applied='4')

    def _hold_skewness_at_the_body_cell(self, quality: dict) -> None:
        """DP-9402. Where the Auto cell follows the body, hold boundary
        faces to the skewness checkMesh judges them by (4).

        At the body's own cell snapping left one face of skewness 4.2 on
        buildings and 5.1 on drivaer; at 4 neither has one, with the same
        cells. Only the shipped 20 is replaced; a value the project sets is
        written as set.
        """
        asked = quality.get('maxBoundarySkewness')
        try:
            shipped = float(asked) == 20
        except (TypeError, ValueError):
            return
        if not shipped or not self._auto_follows_body():
            return
        quality['maxBoundarySkewness'] = '4'
        self.warn(
            'meshQuality.maxBoundarySkewness.auto_follows_body',
            'With an outer domain the Auto cell is sized on the bodies, and '
            'maxBoundarySkewness is written as 4, the limit checkMesh judges '
            'boundary faces by.',
            field_id='quality.thresholds.max_boundary_skewness',
            requested=asked, applied='4', severity='info')

    def wants_mesh_quality_dict(self) -> bool:
        """Whether the project asked checkMesh to use its own criteria."""
        raw = self._v('meshCheck/userDefinedChecks', False)
        if isinstance(raw, str):
            return raw.strip().lower() in ('true', '1', 'yes', 'on')
        return bool(raw)

    def mesh_quality_dict(self) -> str:
        """``system/meshQualityDict`` -- what ``checkMesh -meshQuality`` reads.

        Plan 31 (``checkmesh.thresholds_and_region``). MEASURED on OpenFOAM 13
        build ``13-58ed5c2046ef``: with this file present, ``checkMesh
        -meshQuality`` prints "Enabling user-defined geometry checks" and
        writes the offending faces to a ``meshQualityFaces`` set; without it
        the flag aborts the run. The keys are the mesher's own, verbatim, so
        the verdict is against the limits snappyHexMesh was asked to hold --
        and the ``relaxed`` sub-dictionary is carried through, which v13
        accepts (measured) and ignores.
        """
        return format_dictionary_file(
            'meshQualityDict', self._quality_controls())

    def _feature_files(self) -> list:
        """Reference the OpenFOAM-generated ``.eMesh`` for explicit feature snapping.

        ``surfaceFeatures`` is stage one of the standard sequence and writes
        ``<surface-stem>.eMesh`` next to the tri-surface; snappy consumes it here
        rather than a VTK-derived ``.obj``. The level is the strongest configured
        feature-edge refinement (0 when none), i.e. capture features without extra
        refinement.
        """
        entries = []
        attached = False
        for item in self.surfaces:
            pieces = self._feature_pieces(item)
            if pieces:
                # Plan 37 #2(a): each piece carries its own groups' level.
                for piece in pieces:
                    entry = {'file': f'"{piece["name"]}.eMesh"'}
                    kind, value = piece['spec']
                    if kind == 'levels':
                        attached = True
                        entry['levels'] = [[distance, level]
                                           for distance, level in value]
                    else:
                        entry['level'] = value
                    entries.append(entry)
                continue
            self._warn_inherited_feature_level(item)
            entry = {'file': f'"{Path(item["file"]).stem}.eMesh"'}
            bands = self._surface_feature_bands(item)
            # C31-11. ``refinementFeatures.C:188-231`` reads ``levels`` when
            # it is present and falls back to the single ``level`` only when
            # it is not, so the two are alternatives rather than a pair.
            if bands:
                attached = True
                entry['levels'] = [[distance, level] for distance, level in bands]
            else:
                entry['level'] = self._surface_feature_level(item)
            entries.append(entry)
        self._warn_of_bands_without_group('castellation/refinementSurfaces')
        if entries and not attached and self._elements('castellation/featureBands'):
            # Bands exist and none of them reached a file. Silence here would
            # be a ramp the user authored, saw in the table, and never got.
            self.warn(
                'refinement.feature_bands.unattached',
                'feature refinement bands are configured, but none of them '
                'names a surface refinement group that a staged surface '
                'resolves to, so every feature file was written with its '
                'single level instead',
                field_id='castellation/featureBands',
                requested='levels ramp', applied='level',
                severity='warning')
        return entries

    def _feature_band_ramp(self, group_name: str) -> tuple:
        """The ``(distance level)`` ramp authored against *group_name*.

        Returned in the order OpenFOAM 13 demands and validated here rather
        than at the mesher: ``refinementFeatures.C:206-224`` aborts the run
        with a FatalError if distance does not strictly increase or level does
        not fall, and it does so after the dictionary is already on disk.
        """
        if not str(group_name or '').strip():
            return ()
        rows = []
        for band in self._elements('castellation/featureBands').values():
            if str(self._item_value(band, 'groupName', '')) != str(group_name):
                continue
            rows.append((float(self._item_value(band, 'distance', 0.0)),
                         int(self._item_value(band, 'level', 0))))
        rows.sort(key=lambda pair: pair[0])
        for index in range(1, len(rows)):
            if rows[index][0] <= rows[index - 1][0]:
                raise ValueError(
                    f'two feature refinement bands on {group_name} reach the '
                    f'same distance ({rows[index][0]}); OpenFOAM 13 requires '
                    f'each band to reach strictly further than the one before')
            if rows[index][1] > rows[index - 1][1]:
                raise ValueError(
                    f'feature refinement bands on {group_name} refine harder '
                    f'further away (level {rows[index][1]} at '
                    f'{rows[index][0]} after level {rows[index - 1][1]}); '
                    f'OpenFOAM 13 requires the level to fall with distance')
        return tuple(rows)

    def _surface_feature_bands(self, surface: dict) -> tuple:
        """The one ramp every group on this eMesh file agrees on, or ``()``.

        Same rule as :meth:`_surface_feature_level`, and for the same reason:
        ``features`` is a list of *files*, so two groups sharing a file cannot
        ask for two different ramps.

        Unlike the single level, a ramp is never guessed for a surface whose
        prepared groups do not resolve to a refinement row. The level has a
        defensible fallback -- the strongest one configured anywhere, which is
        the safe direction -- but a ramp has no such ordering, and picking one
        group's ramp for another group's edges would refine the wrong part of
        the mesh while looking deliberate. ``_feature_files`` says so out loud
        instead.
        """
        bindings = self._group_geometry_bindings()
        ramps = set()
        for group in self._surface_groups(surface):
            _, refinement = self._surface_refinement(group, bindings)
            if refinement is None:
                continue
            ramps.add(self._feature_band_ramp(
                self._item_value(refinement, 'groupName', '')))
        authored = sorted(ramp for ramp in ramps if ramp)
        if len(authored) > 1:
            raise ValueError(
                f'Foundation 13 reads one levels ramp per eMesh file; split '
                f'{surface["file"]} into per-group sources or use one ramp '
                f'(configured: {authored})')
        return authored[0] if authored else ()

    #: Plan 37 #2(a). The infix of a feature piece's name: the solids of one
    #: staged surface that share a feature level, written as an STL of their
    #: own so surfaceFeatures gives them an eMesh -- and a level -- of their
    #: own. ``<surface stem>_features_<n>``.
    FEATURE_PIECE_INFIX = '_features_'

    def _feature_spec(self, group: dict, bindings: dict) -> tuple:
        """``(spec, own)``: the feature level one group asks for.

        ``spec`` is ``('level', n)`` or ``('levels', ramp)``. A group with no
        refinement row of its own asks for level 0 -- capture its edges, do
        not refine at them -- and ``own`` is False.
        """
        _, refinement = self._surface_refinement(group, bindings)
        if refinement is None:
            return ('level', 0), False
        ramp = self._feature_band_ramp(
            self._item_value(refinement, 'groupName', ''))
        if ramp:
            return ('levels', ramp), True
        return ('level', int(self._item_value(
            refinement, 'featureEdgeRefinementLevel', 0))), True

    def _feature_partitions(self, surface: dict) -> list:
        """``[(spec, [(group, own), ...])]`` for one staged surface.

        One row when every group on the file wants the same feature level,
        which is every case before Plan 37 #2(a) bar the two below. Rows are
        ordered by their first solid name, not by level, so a piece keeps its
        name -- and its eMesh -- when only a level changes.
        """
        if not surface.get('groups'):
            return []
        bindings = self._group_geometry_bindings()
        parts: dict = {}
        for group in self._surface_groups(surface):
            spec, own = self._feature_spec(group, bindings)
            parts.setdefault(spec, []).append((group, own))
        return sorted(parts.items(), key=lambda pair: min(
            name for group, _own in pair[1]
            for name in group['source_regions']))

    def _feature_piece_fingerprint(self) -> list:
        """Which solids go to which piece, for the extraction fingerprint.

        Plan 37 UF20 keeps refinement levels out of the surfaceFeatures
        fingerprint. A level that splits a file, or joins it again, changes
        the files surfaceFeatures has to write, so the grouping goes in --
        and only when some file is split, so every other project keeps the
        fingerprint it recorded.
        """
        rows = []
        try:
            for item in self.surfaces:
                partitions = self._feature_partitions(item)
                if len(partitions) > 1:
                    rows.append([item['file'], [
                        sorted(name for group, _own in members
                               for name in group['source_regions'])
                        for _spec, members in partitions]])
        except ValueError:
            return []
        return rows

    _staged_solid_cache: dict = {}

    def _staged_solids(self, surface: dict):
        """The solid names of a staged ASCII STL, or ``None``.

        ``None`` when the case is not known, the file is not there, or it is
        not an ASCII STL with named solids -- a piece is then not possible.
        """
        if not self.case_dir or Path(surface['file']).suffix.lower() != '.stl':
            return None
        path = Path(self.case_dir) / 'constant' / 'triSurface' / surface['file']
        try:
            stat = path.stat()
        except OSError:
            return None
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        cached = CaseBuilder._staged_solid_cache.get(key)
        if cached is not None:
            return cached
        names: list = []
        try:
            with path.open('rb') as stream:
                if not stream.read(5).lower().startswith(b'solid'):
                    return None
                stream.seek(0)
                for raw in stream:
                    line = raw.strip()
                    if line[:6].lower() == b'solid ' or line.lower() == b'solid':
                        names.append(line[5:].strip().decode(
                            'utf-8', 'replace'))
        except OSError:
            return None
        solids = frozenset(names)
        CaseBuilder._staged_solid_cache = {key: solids}
        return solids

    def _feature_pieces(self, surface: dict) -> list:
        """The pieces one staged surface is extracted as, or ``[]``.

        Plan 37 #2(a). OpenFOAM 13 takes one feature level per eMesh file and
        surfaceFeatures writes one eMesh per surface file, named after it. So
        a surface whose groups wanted different levels either stopped the
        writer (two levels) or -- a group with no refinement row of its own
        beside one with a level -- silently gave every group the one level.
        MEASURED: the inlet and outlet edges of a duct were refined to the
        wall's feature level 3. Each set of solids that shares a level is now
        also written as its own STL, extracted to its own eMesh, and listed
        with its own level.
        """
        partitions = self._feature_partitions(surface)
        if len(partitions) < 2:
            return []
        solids = self._staged_solids(surface)
        if not solids:
            return []
        stem = Path(surface['file']).stem
        pieces = []
        for index, (spec, members) in enumerate(partitions, start=1):
            names = list(dict.fromkeys(
                name for group, _own in members
                for name in group['source_regions']))
            if not names or any(name not in solids for name in names):
                return []
            name = f'{stem}{self.FEATURE_PIECE_INFIX}{index}'
            pieces.append({
                'name': name, 'file': f'{name}.stl', 'source': surface['file'],
                'solids': names, 'spec': spec,
                'groups': [group['display_name'] for group, _own in members]})
        return pieces

    def _warn_inherited_feature_level(self, surface: dict) -> None:
        """Say which groups take another group's feature level (Plan 37 #2(a)).

        Only when the file could not be split into pieces: a group with no
        refinement row of its own shares an eMesh file with groups that have
        one, and OpenFOAM 13 refines the whole file's edges to that level.
        """
        try:
            partitions = self._feature_partitions(surface)
        except ValueError:
            return
        if len(partitions) < 2:
            return
        inheriting = [group['display_name'] for _spec, members in partitions
                      for group, own in members if not own]
        owners = [group['display_name'] for _spec, members in partitions
                  for group, own in members if own]
        specs = sorted({spec for spec, members in partitions
                        if any(own for _group, own in members)})
        if not inheriting or not owners or len(specs) != 1:
            return
        kind, value = specs[0]
        level = (f'level {value}' if kind == 'level'
                 else f'the ramp {[list(pair) for pair in value]}')
        self.warn(
            'refinement.feature_level.inherited',
            f'{", ".join(inheriting)} '
            f'{"has" if len(inheriting) == 1 else "have"} no refinement '
            f'group of its own but share {surface["file"]} with '
            f'{", ".join(owners)}; OpenFOAM 13 refines every feature edge of '
            f'one file to one level, so their feature edges are refined to '
            f'{level} too. The file could not be split per solid (it is not '
            f'an ASCII STL with named solids); give them a refinement group '
            f'of their own to choose their level',
            field_id='castellation/refinementSurfaces',
            requested={name: 0 for name in inheriting}, applied=level,
            severity='warning')

    def stage_feature_pieces(self, case_dir) -> list:
        """Write each feature piece next to the surface it is cut from.

        The piece is the surface's own ``solid ... endsolid`` blocks, copied
        byte for byte. Pieces no longer asked for are removed; nothing else in
        the directory is touched.
        """
        case_dir = Path(case_dir)
        self.case_dir = case_dir
        tri_surface = case_dir / 'constant' / 'triSurface'
        keep = set()
        written = []
        for item in self.surfaces:
            pieces = self._feature_pieces(item)
            if not pieces:
                continue
            blocks = _stl_solid_blocks(tri_surface / item['file'])
            for piece in pieces:
                destination = tri_surface / piece['file']
                temporary = destination.with_suffix('.stl.tmp')
                with temporary.open('wb') as stream:
                    for name in piece['solids']:
                        for block in blocks.get(name, ()):
                            stream.write(block)
                replace_retrying(temporary, destination)
                keep.add(destination.name)
                written.append(destination)
        if tri_surface.is_dir():
            # Pieces of the staged surfaces, and of any staged surface
            # (``surface_<id>``) since removed; nothing a user put here.
            stems = {Path(item['file']).stem for item in self.surfaces}
            for old in tri_surface.glob(f'*{self.FEATURE_PIECE_INFIX}*.stl'):
                stem = old.name.rsplit(self.FEATURE_PIECE_INFIX, 1)[0]
                if old.name not in keep and (
                        stem in stems or stem.startswith('surface_')):
                    old.unlink(missing_ok=True)
                    self._drop_edges_of(old)
        return written

    def _drop_edges_of(self, surface: Path) -> None:
        """The edges file of a staged *surface* goes with it (DP-8147)."""
        for suffix in ('.eMesh', '.eMesh.gz'):
            surface.with_name(surface.stem + suffix).unlink(missing_ok=True)

    def interface_pairs(self) -> list[dict]:
        """The project's surface relations, in group-manifest shape.

        F-13 put the ``interfacePairs`` rows into the group manifest so the
        coupling readers found them. Plan 49 SR4: the one store of a coupling
        is the SR1 relation (``surfaceRelations``); the legacy rows are
        converted into relations on open, so the manifest now lists the
        relations -- conformal, non-conformal and periodic (``cyclic``) --
        each with its regions, state and transform. The scope tokens are the
        prepared ``patch_uuid`` values, which is what the readers join on.
        A relation the route cannot build is refused when the dictionaries
        are written, after this manifest says what was asked. Relations that
        cannot be read at all fail the build, named (Plan 50 IP23).
        """
        from foammesh.db import surface_intent as model
        from .surface_roles import relation_label, relation_transform

        intent = self._read_surface_intent()
        uuids = self._bound_patch_uuids()
        coupling = {model.CONFORMAL: 'conformal',
                    model.NON_CONFORMAL: 'non_conformal',
                    model.PERIODIC: 'cyclic'}
        pairs = []
        for key, relation in sorted(intent.relations.items(),
                                    key=lambda item: str(item[0])):
            if not isinstance(relation, dict):
                continue
            kind = model._text(relation.get('kind'))
            sides = {}
            for side in ('owner', 'neighbour'):
                row_key = relation.get(f'{side}Surface')
                sides[side] = (
                    uuids.get(str(row_key)) if row_key is not None else None
                ) or model._text(relation.get(f'{side}PatchUuid'))
            transform = relation_transform(relation)
            pairs.append({
                'pair_id': relation_label(relation, str(key)),
                'name': model._text(relation.get('name')),
                'relation_id': model._text(relation.get('relationId')),
                'coupling': coupling.get(kind, kind),
                'transform': transform['transform'],
                'master_scope_id': sides['owner'],
                'slave_scope_id': sides['neighbour'],
                'shared_surface': model._flag(relation.get('sharedSurface')),
                'owner_region': model._text(relation.get('ownerRegion')),
                'neighbour_region': model._text(
                    relation.get('neighbourRegion')),
                'state': model._text(relation.get('state')),
                'state_reason': model._text(relation.get('stateReason')),
                **{name: value for name, value in transform.items()
                   if name != 'transform'},
            })
        return pairs

    def _read_surface_intent(self):
        """:meth:`_surface_intent` for the hand-off manifest (Plan 50 IP23).

        A project with no relations has an empty model, which is not an
        error; a model that cannot be read is, and the manifest would
        otherwise go out without its couplings.
        """
        try:
            return self._surface_intent()
        except Exception as error:  # noqa: BLE001 - reported, then raised
            logger.warning('surface relations could not be read',
                           exc_info=True)
            raise ValueError(
                f'The surface relations could not be read for the hand-off '
                f'manifest ({error_words(error)}), so the mesh '
                f'dictionaries cannot be written.') from error

    def _manifest_binding_keys(self) -> dict[str, str] | None:
        """The group bindings for the manifest, or ``None`` when the writer
        refuses them (Plan 50 IP23).

        The ambiguous-binding refusal is a ``ValueError`` the dictionary
        writers raise themselves, by name; the manifest lists nothing bound
        for it. Anything else is a failure to read, and fails the build.
        """
        try:
            return self._group_geometry_binding_keys()
        except ValueError as refusal:
            logger.info('hand-off manifest binds no surface group: %s',
                        refusal)
            return None
        except Exception as error:  # noqa: BLE001 - reported, then raised
            logger.warning('surface groups could not be bound',
                           exc_info=True)
            raise ValueError(
                f'The prepared surface groups could not be bound to the '
                f'configuration ({error_words(error)}), so the '
                f'mesh dictionaries cannot be written.') from error

    def _bound_patch_uuids(self) -> dict[str, str]:
        """``{geometry row key: prepared patch uuid}`` of the bound groups."""
        keys = self._manifest_binding_keys()
        if keys is None:
            return {}
        by_name = {group['solver_name']: group
                   for group in self._prepared_groups()}
        return {key: str(by_name[name].get('patch_uuid') or '')
                for name, key in keys.items() if name in by_name}

    def couplings(self) -> list[dict]:
        """The couplings the mesh needs after it is split into its regions.

        Plan 49 SR4 (DP-5761, DP-5762, DP-5791). OpenFOAM 13 couples two
        regions non-conformally, and joins a periodic pair on a snapped mesh,
        only with ``createNonConformalCouples`` -- and only *after*
        ``splitMeshRegions``, which drops every coupling made before it (SR0
        probe 2). The mesher cannot run it, so the case records here, with
        the names the dictionaries gave the patches, what the export must
        couple; the export reads it from the group manifest. Engine-agnostic:
        a route that publishes the same patch names can record the same list.

        Only valid relations are listed; an invalid one is refused when the
        dictionaries are written.
        """
        from foammesh.db import surface_intent as model
        from .surface_roles import relation_label

        intent = self._read_surface_intent()
        keys = self._manifest_binding_keys()
        if keys is None:
            return []
        names = {key: name for name, key in keys.items()}
        result = []
        for key, relation in sorted(intent.relations.items(),
                                    key=lambda item: str(item[0])):
            if not isinstance(relation, dict):
                continue
            if model._text(relation.get('state')) != model.VALID:
                continue
            kind = model._text(relation.get('kind'))
            if kind != model.NON_CONFORMAL:
                continue
            if self._zone_interface(intent, relation) is not None:
                # DP-6678. A cell-zone body's interface joins no two
                # regions: the export splits its faces into the pair and
                # couples them inside the one region (``zone_split``).
                continue
            owner = names.get(str(relation.get('ownerSurface')))
            neighbour = names.get(str(relation.get('neighbourSurface')))
            if not owner or not neighbour:
                continue
            record = {
                'kind': 'non_conformal',
                'name': foam_word(relation_label(relation, str(key))),
                'relation_id': model._text(relation.get('relationId')),
                'owner_patch': owner,
                'neighbour_patch': neighbour,
            }
            # The owner side is cut as a baffle; the side snappy names
            # ``<owner>_slave`` is the neighbour side, renamed after the
            # split. The zone each side's region takes, where the
            # relation names a body, says which side is which. A side named
            # by a region of the mesh itself (a seeded region) takes that
            # region's name: the export names the zone it makes around the
            # region's point after the region.
            record['baffle_patch'] = f'{owner}_slave'
            for side in ('owner', 'neighbour'):
                reference = model._text(relation.get(f'{side}Region'))
                volume_key = model.region_key(reference)
                volume = (None if volume_key is None else
                          self._collection_item('geometry', volume_key))
                zone = model.region_name(reference)
                if volume is not None:
                    try:
                        zone = self._zone_name(volume)
                    except ValueError:
                        zone = None
                record[f'{side}_zone'] = zone
            result.append(record)
        result.extend(self._periodic_couplings(intent))
        return result

    def _periodic_couplings(self, intent) -> list[dict]:
        """The valid periodic pairs, read through SR3's adapter.

        ``surface_intent.periodic_pairs`` is the one reader of periodic
        intent, whichever form it was edited through; its sides are prepared
        patch uuids, published here under the names the dictionaries gave
        them. A pair that is not valid is refused when the dictionaries are
        written (:meth:`_refuse_unbuildable_relations`), so only valid ones
        are listed.
        """
        from foammesh.db import surface_intent as model

        names = {str(group.get('patch_uuid') or ''): group['solver_name']
                 for group in self._prepared_groups()
                 if group.get('patch_uuid')}
        result = []
        for pair in model.periodic_pairs(intent.document):
            if pair['state'] != model.VALID or pair['verification'] == 'failed':
                continue
            if pair.get('statedForm') == model.FORM_CONFORMAL:
                # DP-6678. Refused when the dictionaries are written; never
                # coupled non-conformal behind the person's back.
                continue
            owner = names.get(pair['masterScopeToken'])
            neighbour = names.get(pair['slaveScopeToken'])
            if not owner or not neighbour:
                continue
            record = {'kind': 'periodic',
                      'name': foam_word(pair['name'] or pair['relationId']),
                      'relation_id': pair['relationId'],
                      'owner_patch': owner, 'neighbour_patch': neighbour}
            transform = model._GMSH_TRANSFORM.get(pair['transform'],
                                                  pair['transform'])
            if transform == 'translational':
                record.update(transform='translational', separation=[
                    float(pair['translation'][axis]) for axis in 'xyz'])
            elif transform == 'rotational':
                record.update(
                    transform='rotational',
                    rotationAxis=[float(pair['rotationAxis'][axis])
                                  for axis in 'xyz'],
                    rotationCentre=[float(pair['rotationCentre'][axis])
                                    for axis in 'xyz'],
                    rotationAngle=float(pair['rotationAngleDegrees']))
            else:
                record['transform'] = transform
            result.append(record)
        return result

    def _exclude_points(self) -> tuple[tuple[str, tuple], ...]:
        """Plan 37 UF16: ``(name, point)`` of every exclude point, in metres."""
        rows = []
        for key, item in sorted(
                self._elements('castellation/excludePoints').items(),
                key=lambda pair: int(pair[0]) if str(pair[0]).isdigit()
                else pair[0]):
            name = str(self._item_value(item, 'name', '') or '').strip()
            try:
                point = tuple(float(value) for value in item.vector('point'))
            except Exception:  # noqa: BLE001 - a raw dict row
                raw = self._item_value(item, 'point', {}) or {}
                point = tuple(float(raw.get(axis, 0.0)) for axis in 'xyz')
            rows.append((name or f'exclude {key}', point))
        return tuple(rows)

    def _refuse_void_exclusions(self, excludes, seeds) -> None:
        """Plan 37 UF16: refuse an exclude point OpenFOAM 13 would ignore.

        Measured live: a point off the background mesh, on its boundary or on
        a region seed removes nothing, rc 0, and still switches the run to
        keeping every other space. Only the exact checks are made here; the
        voxel same-space check needs the labelled domain and is the
        preflight's (``core/mesh/exclude_points.preflight``).
        """
        from foammesh.core.mesh.domain_box import domain_box
        from foammesh.core.mesh.exclude_points import ERROR, exact_findings

        try:
            box = domain_box(self.db, geometry_bounds=(
                None if self.bbox is None else self.bbox.to_tuple()))
        except Exception:  # noqa: BLE001 - no box, no domain check
            box = None
        errors = [finding for finding in exact_findings(
            excludes, seeds=seeds, domain=box) if finding.severity == ERROR]
        if errors:
            raise ValueError('; '.join(finding.message for finding in errors))

    def _seeds_leave_them_out(self, castellated, excludes, seeds) -> bool:
        """Whether the exclude points are kept from snappyHexMesh, and why
        (said).

        DP-7983. The region points alone leave out every space closed off
        from them. Given the exclude points too, snappyHexMesh keeps every
        piece without one, and the region point still wins in a space with
        both. MEASURED on v13: cut-off cells of the excluded space stayed
        along its walls (a ball in a box: one piece of 440 cells and many of
        one), and two closed rooms then stopped in Layers ("Multiple outside
        loops"); without the points both cases ended well, with the same
        cells in the wanted space. With a face zone it stops at once
        (DP-7977). So the points are written only when no region point says
        what to keep, and the mesh is tested for their spaces after the run
        (``core/quality/excluded_spaces``).

        A project with no region keeps them, also where the import's
        suggested point stands in for one: that is a guess, often inside the
        body, and the exclude points are what the person said. Only a face
        zone, on which that pair stops, still leaves them out there.
        """
        if not seeds:
            return False
        if self._elements('region'):
            why = 'because the case has region points'
        elif any(isinstance(entry, dict) and (entry.get('faceZone') or any(
                isinstance(part, dict) and part.get('faceZone')
                for part in (entry.get('regions') or {}).values()))
                for entry in castellated['refinementSurfaces'].values()):
            why = 'which stops when a case has exclude points and zones'
        else:
            return False
        names = ', '.join(name for name, _point in excludes)
        one = len(excludes) == 1
        self.warn(
            'exclude.not_written',
            f'The exclude {"point" if one else "points"} {names} '
            f'{"is" if one else "are"} not passed to snappyHexMesh, {why}. '
            f'Only the spaces that hold a region point are kept, so '
            f'{"an" if one else "every"} excluded space that is closed off '
            f'from them is left out of the mesh. The mesh is tested for it '
            f'after the run, and the run fails if the space is in it.',
            field_id='meshing.castellation.exclude_points',
            requested=names, applied='(region points only)')
        return True

    def _fluid_seeds(self) -> tuple[tuple, ...]:
        """Every material point the project defines, in Region page order.

        OpenFOAM Foundation 13 keeps *all* of them. ``refinementParameters.C``
        (v13, lines 81-95) reads ``insidePoints`` as a ``List<point>`` in
        preference to ``insidePoint``, which it reads in preference to the
        ``locationInMesh`` alias; ``outsidePoints``/``outsidePoint`` are the
        matching exclusion keys. The ESI ``locationsInMesh`` key is a different
        feature and does not exist in ``libsnappyHexMesh.so`` at all, so the
        old ``multi_region_seed_truncated`` warning -- which dropped every
        region after the first and justified it with that key's absence -- was
        both lossy and wrong, and is gone.

        The Region page owns the material points, so the current project state
        wins over any value cached in the generation manifest; otherwise a
        stage rerun would silently keep seeding the mesh at the old points.
        """
        # Plan 50 IP23 (DP-6235). No region rows is "no region"; a region
        # whose point cannot be read is not, or the mesh is seeded at the
        # import's suggestion while the user's point is ignored.
        seeds = []
        for key, region in self._elements('region').items():
            try:
                seeds.append(tuple(region.vector('point')))
            except Exception as error:  # noqa: BLE001 - reported, raised
                logger.warning('region %s material point could not be read',
                               key, exc_info=True)
                raise ValueError(
                    f'The material point of region {key} could not be read '
                    f'({error_words(error)}), so the mesh '
                    f'dictionaries cannot be written.') from error
        if seeds:
            return tuple(seeds)
        # DP-8991. A dry pass knows no point yet: the run puts a region into
        # the space it finds, not at the middle of the geometry, and is judged
        # again then. DP-9028: unless it was told where that is.
        to_be = self.__dict__.get('_seed_to_be')
        if to_be is not None:
            return (tuple(float(value) for value in to_be),)
        if (self.prepared_geometry is not None
                and not self.__dict__.get('_dry_pass')):
            seed = self.prepared_geometry.manifest.get('fluid_seed')
            if seed is not None:
                # DP-582 (field audit 0924 snappy-front D9). The import's
                # suggestion is the geometry's centre -- inside a closed body,
                # which is the solid for an external flow. The launch gate
                # refuses a run with no region, but a preview, an exported
                # dictionary or the CLI wrote this point with no word.
                self.warn(
                    'region.seed.suggested',
                    'No fluid region is defined, so the material point was '
                    "taken from the import's suggestion "
                    + place_text(seed)
                    + ', the centre of the geometry. For an external flow '
                    'that point is inside the body and snappy keeps the '
                    'wrong side. Add a region on the Region page.',
                    field_id='regions.items',
                    requested='no region',
                    applied=[float(value) for value in seed])
                return (tuple(seed),)
        restored = getattr(self, '_restored_fluid_seed', None)
        return () if restored is None else (tuple(restored),)

    def _seed_names(self) -> list[str]:
        """What to call each `_fluid_seeds` point in a warning."""
        try:
            regions = list(self.db.getElements('region').items())
        except Exception:  # noqa: BLE001 - no regions: the import's seed
            regions = []
        names = []
        for key, region in regions:
            try:
                name = region.value('name')
            except Exception:  # noqa: BLE001 - a row without a name
                name = None
            names.append(str(name) if name else f'region {key}')
        return names

    #: DP-2639. Staged surfaces read once per file revision.
    _staged_surface_cache: dict = {}

    def _staged_surfaces(self, *, named=False) -> list:
        """The staged triSurface files as polydata, for `_surface_room`;
        *named*, each behind its surface's name."""
        if not self.case_dir:
            return []
        folder = Path(self.case_dir) / 'constant' / 'triSurface'
        found = []
        for surface in self.surfaces:
            path = folder / str(surface.get('file') or '')
            if path.suffix.lower() != '.stl':
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            key = (str(path), stat.st_mtime_ns, stat.st_size)
            polydata = CaseBuilder._staged_surface_cache.get(key)
            if polydata is None:
                try:
                    from vtkmodules.vtkIOGeometry import vtkSTLReader

                    from foammesh.core.geometry.exact_points import (
                        with_exact_points)

                    reader = vtkSTLReader()
                    reader.SetFileName(str(path))
                    reader.Update()
                    polydata = with_exact_points(               # DP-9467
                        reader.GetOutput(), path)
                except Exception:  # noqa: BLE001 - an unreadable file is
                    continue       # no room measured, not a failed write
                CaseBuilder._staged_surface_cache[key] = polydata
            if polydata is not None and polydata.GetNumberOfPoints():
                found.append((surface['name'], polydata) if named
                             else polydata)
        return found

    def _large_room(self, point) -> float | None:
        """DP-8152. `_surface_room` of a large geometry, beside the window."""
        from foammesh.core.mesh import seed_work

        if not self.case_dir:
            return None
        folder = Path(self.case_dir) / 'constant' / 'triSurface'
        paths = [folder / str(surface.get('file') or '')
                 for surface in self.surfaces]
        return seed_work.room(point, [
            path for path in paths
            if path.suffix.lower() == '.stl' and path.is_file()],
            self.case_dir)

    @staticmethod
    def _surface_room(point, surfaces) -> float | None:
        """Distance from *point* to the nearest staged surface, or ``None``."""
        if not surfaces:
            return None
        from foammesh.core.geometry.facets import distance_to

        nearest = math.inf
        for polydata in surfaces:
            nearest = min(nearest, abs(float(distance_to(polydata).EvaluateFunction(
                tuple(float(value) for value in point)))))
        return nearest if math.isfinite(nearest) else None

    #: DP-2639. How a `NUDGE_FRACTIONS` share is said.
    _NUDGE_SHARES = {1: 'a third', 10: 'a thirtieth', 100: 'a three-hundredth'}

    def _seeds_off_faces(self, seeds) -> tuple:
        """DP-2639. Every seed on a face of the mesh, moved a sliver off it.

        snappy finds the cell holding each ``insidePoint``; on a blockMesh
        face (or one castellation adds) it finds two or none, and stops with
        "Point ... is not inside the mesh or on a face or edge". Such a seed
        is moved by `face_clearance.nudge_seed` -- a third of the finest cell,
        or a thirtieth or a three-hundredth near a wall -- and only when the
        move is shorter than half its distance to the nearest staged surface,
        so it cannot cross into another space. What is written is recorded
        (``region.seed.nudged``, requested and applied side by side); a seed
        that cannot be moved provably is written as typed and said
        (``region.seed.on_face``).
        """
        if not seeds:
            return seeds
        try:
            from foammesh.core.mesh.face_clearance import (
                MIN_CLEARANCE, grid_from_topology, max_refinement_level,
                nudge_seed, seed_face_clearance,
            )
            grid = grid_from_topology(self.background_topology())
            level = max_refinement_level(self.db) if grid is not None else 0
        except Exception:  # noqa: BLE001 - no grid: no face to be on
            return seeds
        if grid is None:
            return seeds
        names = self._seed_names()
        surfaces = None
        written = []
        for index, seed in enumerate(seeds):
            try:
                point = tuple(float(value) for value in seed)
                clearance = seed_face_clearance(point, grid, level)
            except Exception:  # noqa: BLE001 - an unreadable seed is kept
                clearance = None
            if clearance is None or clearance.relative >= MIN_CLEARANCE:
                written.append(seed)
                continue
            room = self._large_room(point)
            if room is None:
                if surfaces is None:
                    surfaces = self._staged_surfaces()
                room = self._surface_room(point, surfaces)
            nudge = nudge_seed(point, grid, level, room)
            name = names[index] if index < len(names) else f'seed {index + 1}'
            axis = 'xyz'[clearance.axis]
            where = (f'{clearance.relative:.3g} of a {clearance.cell:.4g} m '
                     f'cell from a face along {axis}')
            typed = [float(value) for value in point]
            if nudge is None or not nudge.fraction:
                why = ('there is no staged surface to measure its room '
                       'against' if room is None else
                       f'it is {room:.3g} m from a wall, too near to move '
                       'it provably within its own space')
                self.warn(
                    'region.seed.on_face',
                    f'{name} seed lies on a face of the mesh ({where}) and '
                    f'was written as typed: {why}. snappy may not find the '
                    'cell it is in. Move the seed off the face on the '
                    'Regions step.',
                    field_id='regions.items', requested=typed,
                    applied=typed)
                written.append(seed)
                continue
            ratio = round((1.0 / 3.0) / nudge.fraction)
            share = self._NUDGE_SHARES.get(ratio, f'{nudge.fraction:.3g}')
            self.warn(
                'region.seed.nudged',
                f'{name} seed lay on a face of the mesh ({where}), where '
                'snappy finds no cell for it. It is written '
                f'{nudge.distance:.3g} m off the face ({share} of the finest '
                f'cell), well inside the {room:.3g} m between the seed and '
                'the nearest surface, so it is still in the same space.',
                field_id='regions.items', requested=typed,
                applied=[float(value) for value in nudge.moved])
            written.append(tuple(nudge.moved))
        return tuple(written)

    def _fluid_seed(self):
        """The first material point, for the single-valued manifest record.

        Kept as it was -- one point or ``None`` -- because the generation
        manifest records one seed. Only the dictionary writer needs them all.
        """
        seeds = self._fluid_seeds()
        return seeds[0] if seeds else None

    def _owning_volume(self, geometry):
        """The volume element a surface belongs to, or ``None``.

        An imported closed surface arrives as a volume row with the surfaces
        that bound it hanging off it (``geometry_page.py:803-837``), and the
        back-reference is the child's ``volume`` field.
        """
        volume_id = self._item_value(geometry, 'volume')
        if volume_id is None or str(volume_id) == '':
            return None
        elements = self._elements('geometry')
        volume = elements.get(str(volume_id))
        if volume is None:
            volume = elements.get(volume_id)
        if volume is None:
            return None
        kind = self._item_value(volume, 'gType')
        return volume if kind == 'volume' else None

    def _zone_name(self, volume) -> str:
        """The cell zone a volume row stands for, written as a word."""
        name = str(self._item_value(volume, 'name', '') or '')
        if not cell_zone_word(name):    # CHT1: a digit-led name, made a word
            raise ValueError(
                f'{name!r} is not a valid OpenFOAM cell zone name; give the '
                'volume a name')
        # DP-7808. Two names that make one word are written as two zones.
        words = cell_zone_words(cell_zone_names({'geometry': {
            key: {field: self._enum_value(self._item_value(row, field))
                  for field in ('gType', 'cfdType', 'name')}
            for key, row in self._elements('geometry').items()}}))
        return words.get(name) or cell_zone_word(name)

    #: DP-8086. Set by `_refinement_surfaces`.
    _zone_refusals: list = []

    def _refinement_surfaces(self) -> dict:
        result: dict[str, dict] = {}
        bindings = self._group_geometry_bindings()
        binding_keys = self._group_geometry_binding_keys()
        intent = self._surface_intent()
        self._refuse_unbuildable_relations(intent)
        omitted = self._omitted_interface_sides(intent)
        for surface in self.surfaces:
            # Called on the class so ``self`` stays whatever was handed in:
            # the same body serves the dry run (``surface_role_refusals``).
            entry = CaseBuilder._surface_refinement_entry(
                self, surface, bindings, binding_keys, intent, omitted)
            if entry is not None:
                result[surface['name']] = entry
        # Plan 31. The open primitives refine as surfaces, not as regions.
        result.update(self._open_primitive_refinement_surfaces())
        result.update(self._closed_primitive_refinement_surfaces())
        self._warn_primitive_surface_bindings()
        # Plan 37 UF14. The farfield is a boundary -- ``patchInfo``, no
        # ``faceZone`` -- so snappy keeps only the seeded side of it. Every
        # other primitive keeps DP-668's internal faceZone.
        if self._cut_farfield() is not None:
            from foammesh.core.mesh import snappy_farfield
            result[snappy_farfield.GEOMETRY_KEY] = (
                snappy_farfield.refinement_entry())
        self._say_bodies_without_their_zone(result)
        # Raised where the dictionary is written; others only read the names.
        self._zone_refusals = (self._faces_open_to_the_block(intent)
                               + self._zone_bodies_out_of_reach(result))
        self._zone_points_clear_of_shapes(result)
        self._zone_refusals += self._zones_with_walls_all_round(result)
        self._say_regions_in_drawn_walls(result)
        self._say_overlapping_zones(result)
        return result

    #: ``_faces_open_to_the_block`` of the cases already read.
    _open_faces_cache: dict = {}

    def _faces_open_to_the_block(self, intent) -> list:
        """The refusal of the internal faces of each body that have nothing of
        the mesh behind them.

        DP-8944. snappyHexMesh goes through an internal face. MEASURED on a
        case of one box with all its faces internal: the background block was
        meshed, with none of the walls, and given as the mesh.
        """
        from foammesh.db import surface_intent as model

        document = intent.document
        rows = document.get('geometry') or {}
        faces = {}
        for key, row in rows.items():
            if (model._is_surface(row) and row.get('path')
                    and intent.role(key) in model.ZONE_FACE_ROLES):
                faces.setdefault(model._text(row.get('volume')), []).append(
                    str(key))
        refused = []
        for volume, own in faces.items():
            try:
                walls = self._judged_zone(intent, 'walls', volume, ())
            except Exception as error:  # noqa: BLE001 - judged when made
                logger.info('the faces of %s were not judged: %s',
                            volume, error)
                continue
            names = [str(rows[key].get('name')) for key in rows
                     if str(key) in own and str(key) in walls]
            if not names:
                continue
            one = len(names) == 1
            if all(intent.role(key) == model.JUMP for key in rows
                   if str(key) in own and str(key) in walls):
                # DP-9085. Set on an outer wall of the only solid there.
                refused.append(SurfaceRoleRefusal(
                    ', '.join(names), f'{"it is a" if one else "they are"} '
                    f'jump {"surface" if one else "surfaces"}, and '
                    'nothing that is meshed lies on '
                    f'{"its" if one else "their"} other side, so there is no '
                    'flow through it',
                    f'On the Geometry page make {"it an" if one else "them"} '
                    f'external {"boundary" if one else "boundaries"}, and set '
                    'the jump on a wall two solids share or on a sheet '
                    'inside the body.'))
                continue
            refused.append(SurfaceRoleRefusal(
                ', '.join(names), f'{"it is an" if one else "they are"} '
                f'internal {"face" if one else "faces"}, and nothing that is '
                f'meshed lies on {"its" if one else "their"} other side, so '
                'the mesh would go through and fill the background block',
                f'On the Geometry page make {"it an" if one else "them"} '
                f'external {"boundary" if one else "boundaries"}. If the '
                'space around the body is to be meshed, put the point of a '
                'region there.'))
        return refused or self._zone_faces_in_part(intent)

    def _held_triangles(self, rows):
        """What says that the shapes of the case are the ones read before."""
        read = self.db.geometryPolyData
        return tuple(
            (str(key), str(row['path']), read(row['path']).GetMTime())
            if row.get('path') else
            (str(key), json.dumps(row, sort_keys=True, default=str))
            for key, row in rows.items() if isinstance(row, dict))

    def _zones_with_walls_all_round(self, surfaces) -> list:
        """Name the cells of an imported body that is a cell zone and has no
        face inside the mesh.

        DP-8944. The zone on the only solid keeps its walls, so none of its
        surfaces can carry the cell zone. Its cells are the ones the point of
        a region in it reaches, and :meth:`_name_zone_parts` writes them.
        Where no point lies in it the mesh would not hold the zone: the
        refusals of those are returned. DP-8960. One that an interface joins
        to the space of a region is reached through it: snappyHexMesh gives a
        shared face the cell zone of one side only.
        """
        from foammesh.core.geometry import clear_point, zone_cells, zone_faces
        from foammesh.db import surface_intent as model

        parts = self.__dict__.setdefault('_zone_parts', [])
        several = len(self._elements('region')) > 1
        refused = []
        made = {entry.get('cellZone') for entry in surfaces.values()}
        seeds = None
        for key, volume in self._elements('geometry').items():
            if (self._item_value(volume, 'gType') != 'volume'
                    or self._item_value(volume, 'shape') != 'triSurfaceMesh'
                    or str(self._enum_value(self._item_value(
                        volume, 'cfdType')) or '') != 'cellZone'
                    or self._zone_name(volume) in made):
                continue
            if seeds is None:
                seeds = self._seeds_off_faces(self._fluid_seeds())
            skin = self._body_triangles(str(key)) if seeds else None
            if skin is None:
                continue
            held = (zone_cells.inside(clear_point.wall_of(*skin)[0], seeds)
                    if seeds else ())
            found = [tuple(map(float, seed))
                     for seed, holds in zip(seeds, held) if holds]
            name = str(self._item_value(volume, 'name'))
            intent = self._surface_intent()
            joined = any(
                intent.role(surface) in model.INTERFACE_ROLES
                for surface in zone_faces.bounding_surfaces(
                    intent.document, str(key)))
            if not found and joined and seeds and not several:
                point = self._body_inside_point(str(key))
                found = [tuple(map(float, point))] if point else []
            if found and not several:       # several name their own cells
                parts.append((self._zone_name(volume), found[0]))
            elif seeds and not found and not joined:
                refused.append(SurfaceRoleRefusal(
                    name, 'it is to be a cell zone, and walls close it off '
                    'from the space that is meshed, so the mesh has no cells '
                    'for it',
                    'On the Geometry page make its surfaces inside the mesh '
                    f'internal faces, or put the point of a region in {name}.',
                    subject='Body'))
        return refused

    def _zone_bodies_out_of_reach(self, surfaces) -> list:
        """The refusal of each imported zone body the mesh would not hold.

        DP-8086. The cells of a zone are those snappyHexMesh reaches from its
        inside point. In a body thinner than the cells the cell of that point
        has its centre outside, nothing stands round it, and the zone took
        the whole duct (measured: a plate of 1 mm, 202,648 of 202,648 cells,
        and the check said good). The point is put in a cell of the body where
        there is one (``core/geometry/zone_cells``); where there is none the
        body is named here, before the mesher runs, with the size it needs.

        DP-8129. A body outside the space that is meshed stopped the run with
        "Point (...) is not inside the mesh": it is named here too.
        """
        from foammesh.core.geometry import zone_cells

        bodies = self._seeded_zone_bodies(surfaces)
        if not bodies:
            return []
        grid, coarser = self._grid_the_levels_halve()
        if grid is None:
            return []
        refused = []
        for key, name, entries, skin in bodies:
            point = tuple(float(v) for v in entries[0]['insidePoint'])
            try:
                around, space = self._space_without(skin, surfaces, str(key))
                if around and space is None:
                    refused.append(SurfaceRoleRefusal(
                        name, 'it is to be a cell zone and lies outside '
                        f'{around}, which holds the space that is meshed, so '
                        'the mesh has no cells for it',
                        f'On the Geometry page move {name} into {around}, or '
                        'delete it.', subject='Body'))
                    continue
                asked, given = self._levels_at(entries, surfaces, skin[1])
                found = zone_cells.place(
                    point, *skin, grid, [n + coarser for n in asked], space,
                    [n + coarser for n in given])
            except Exception as error:  # noqa: BLE001 - judged when made
                logger.info('the cells of %s were not foreseen: %s',
                            name, error)
                continue
            if found is None or found.point == point:
                continue
            if found.point is None:
                refused.append(self._too_thin_for_its_zone(
                    name, found, coarser))
                continue
            for entry in entries:
                entry['insidePoint'] = list(found.point)
            if point not in self.__dict__.get('_measured_points', ()):
                self.warn(
                    'zone.inside_point.moved',
                    f'The cell that holds the inside point of {name} has its '
                    f'middle outside {name}, and the zone would have taken '
                    'the cells round it. The point is written at '
                    f'{place_text(found.point)}, '
                    f'in a cell of {name}.', field_id='geometry',
                    requested=list(point), applied=list(found.point))
        return refused

    def _seeded_zone_bodies(self, surfaces) -> list:
        """``(row key, name, entries, closed surface)`` of each imported body
        whose cell zone is reached from its inside point."""
        seeded = {}
        for entry in surfaces.values():
            if entry.get('cellZone') and entry.get('insidePoint') \
                    and entry.get('mode') == 'insidePoint':
                seeded.setdefault(str(entry['cellZone']), []).append(entry)
        found = []
        for key, volume in self._elements(
                'geometry').items() if seeded else ():
            if (self._item_value(volume, 'gType') != 'volume'
                    or self._item_value(volume, 'shape') != 'triSurfaceMesh'):
                continue
            entries = seeded.get(self._zone_name(volume))
            skin = self._body_triangles(str(key)) if entries else None
            if skin is not None:
                found.append((str(key), str(self._item_value(
                    volume, 'name', key)), entries, skin))
        return found

    def _grid_the_levels_halve(self) -> tuple:
        """The background grid, and how much higher every level is written;
        ``(None, 0)`` where the grid is not known."""
        # The unit box stands for "not known" where only a part is asked for.
        if self.bbox is None or self._bbox_tuple(
                self.bbox) == (0, 1, 0, 1, 0, 1):
            return None, 0
        try:
            from foammesh.core.mesh.face_clearance import grid_from_topology
            # Plan 37 #7. Every level is written this much higher.
            return (grid_from_topology(self.background_topology()), int(
                (self._farfield_coarsening() or {}).get('level', 0)))
        except Exception:  # noqa: BLE001 - the mesh is judged when it is made
            return None, 0

    #: What was read of the surfaces themselves; no setting changes it.
    _READ = ('_triangles_read', '_walls_built', '_points_read',
             '_thickness_read')

    def body_levels(self, prepared_geometry, read=None, across=1) -> dict:
        """``{body row key: Place}`` of the bodies the levels of the case are
        too coarse for, each with the ``level`` that puts its cells in it.

        DP-8155. For the size proposal, by the reading that refuses the case
        (:meth:`_zone_bodies_out_of_reach`). Only the level every cell at the
        surface is sure to get counts: a flat plate does not get the highest
        one, which is for curved places. A solid region is read the same way;
        its point is the person's and stays where it is.

        *across* is how many cells are asked for through a body (DP-8175).
        *read* is a dict that carries what was read of the surfaces to the
        next builder over the same prepared geometry.
        """
        from dataclasses import replace

        from foammesh.core.geometry import zone_cells

        for name in self._READ if read is not None else ():
            self.__dict__[name] = read.setdefault(name, {})
        self.prepared_geometry = prepared_geometry
        self.surfaces = staged_surface_plan(prepared_geometry)
        self.surfaces = self._apart_by_role()
        self._take_the_box_of(prepared_geometry)
        surfaces = self._dry_refinement_entries(self._surface_intent(), [])
        bodies = [(*row, tuple(float(v) for v in row[2][0]['insidePoint']),
                   True) for row in self._seeded_zone_bodies(surfaces)]
        known = {row[0] for row in bodies}
        bodies += [row for row in self._solid_bodies(surfaces)
                   if row[0] not in known]
        grid, coarser = (self._grid_the_levels_halve() if bodies
                         else (None, 0))
        if grid is None:
            return {}
        wanted = {}
        for key, name, entries, skin, point, movable in bodies:
            try:
                around = None
                if movable:
                    outside, around = self._space_without(skin, surfaces, key)
                    if outside and around is None:
                        continue
                asked, given = self._levels_at(entries, surfaces, skin[1])
                measured = self.__dict__.setdefault('_thickness_read', {})
                if across > 1 and id(skin) not in measured:
                    measured[id(skin)] = zone_cells.thickness(*skin)
                need = zone_cells.needed(
                    point, *skin, grid, asked[0] + coarser,
                    given[0] + coarser, around, movable, across,
                    measured.get(id(skin)))
                if need is not None:
                    wanted[key] = replace(
                        need, level=max(need.level - coarser, 0),
                        least=max(need.least - coarser, 0))
            except Exception as error:  # noqa: BLE001 - judged when made
                logger.info('no level was found for %s: %s', name, error)
        return wanted

    def level_across(self, prepared_geometry, width, across=1, smallest=0.0,
                     body=False):
        """The level that puts *across* cells, and never less than hold it
        (``thin_spaces.CELLS``), through a place *width* wide, with no cell
        asked for below *smallest*; ``None`` when the grid is not one box
        (DP-8245). *body*: the place is a body the fluid goes round. It gets
        no fewer than *across* cells, its edges too: where no line from cell
        to cell meets a small body only its edges refine anything."""
        from foammesh.core.geometry import thin_spaces, zone_cells

        self._take_the_box_of(prepared_geometry)
        grid, coarser = self._grid_the_levels_halve()
        if grid is None or zone_cells._faces(grid, 0) is None:
            return None
        base = zone_cells._size(grid, 0)
        least = max(0, math.ceil(math.log2(
            base * thin_spaces.CELLS / width) - 1e-6))
        if body:
            level = max(0, math.ceil(math.log2(
                base / max(width / max(across, 1), smallest)) - 1e-6))
            return zone_cells.Place(
                None, width, max(level - coarser, 0), base / 2 ** level,
                least=max(min(least, level) - coarser, 0), edges=True)
        # The nearest level, as for a gap the size field measured.
        level = max(least, round(math.log2(
            base / max(width / max(across, 1), smallest))))
        return zone_cells.Place(
            None, width, max(level - coarser, 0), base / 2 ** level,
            least=max(least - coarser, 0))

    def faces_inside(self, prepared_geometry) -> set:
        """The patches of the face zones inside the mesh, both sides of each,
        read with nothing written: no layer grows on them (DP-7802)."""
        return self.faces_without_layers(prepared_geometry)[0]

    def faces_without_layers(self, prepared_geometry) -> tuple[set, set]:
        """:meth:`faces_inside`, and the patches of the baffles, where no
        layer grows either (DP-7571)."""
        self.prepared_geometry = prepared_geometry
        self.surfaces = staged_surface_plan(prepared_geometry)
        self.surfaces = self._apart_by_role()
        self._take_the_box_of(prepared_geometry)
        entries = self._dry_refinement_entries(self._surface_intent(), [])
        return (set(self.baffle_patch_names(entries, 'internal')),
                set(self.baffle_patch_names(entries)))

    def _solid_bodies(self, surfaces) -> list:
        """``(row key, name, entries, closed surface, point, False)`` of the
        smallest imported body round the point of each solid region."""
        from foammesh.core.geometry import clear_point, zone_cells

        seeds = [tuple(float(value) for value in region.vector('point'))
                 for region in self._elements('region').values()
                 if str(self._item_value(region, 'type')) == 'solid']
        entries = {}
        for name, row in self._bodies_of_files().items() if seeds else ():
            if name in surfaces:
                entries.setdefault(row, []).append(surfaces[name])
        bodies = []
        for (key, name), own in entries.items():
            skin = self._body_triangles(key)
            if skin is not None:
                bodies.append((zone_cells.volume(*skin), key, name, own, skin,
                               clear_point.wall_of(*skin)[0]))
        found = {}
        for seed in seeds:
            for _size, key, name, own, skin, wall in sorted(
                    bodies, key=lambda row: row[:2]):
                if zone_cells.inside(wall, [seed])[0]:
                    found.setdefault(key, (key, name, own, skin, seed, False))
                    break
        return list(found.values())

    def _levels_at(self, entries, surfaces, corners) -> tuple:
        """The levels asked for at a body's surface, the surest first (finer
        where it is curved and beside a finer surface); and those the cells
        there have whatever its faces cut: at its edges, in a refinement
        volume."""
        sure = max(int(entry['level'][0]) for entry in entries)
        most = [int(entry['level'][1])
                + int(entry.get('gapLevelIncrement') or 0)
                for entry in entries]
        box = [[pick(corner[axis] for corner in corners)
                for axis in range(3)] for pick in (min, max)]
        edges, given = 0, []
        for surface in self.surfaces:
            entry = surfaces.get(surface['name'])
            if entry is None:
                continue
            if any(entry is own for own in entries):
                edges = max(edges, self._surface_feature_level(surface))
            elif int(entry['level'][1]) > sure:
                path = self._surface_file(surface)
                if path is None or self._comes_near(path, *box):
                    most.append(int(entry['level'][1]))
        for _key, name, refinement in self._refinement_region_rows(
                warn=False):
            mode = str(self._item_value(refinement, 'mode', 'inside'))
            given += [int(band[1]) for band in self._refinement_bands(
                refinement, name, mode)]
        return [sure, *range(sure + 1, max(most) + 1)], [edges, *given]

    @staticmethod
    def _comes_near(path, low, high) -> bool:
        """Does a facet of the STL at *path* reach the box, or one of its
        size beside it?"""
        import numpy as np

        from foammesh.core.geometry.body_regions import _triangles

        triangles, places = _triangles([path])
        if not triangles:
            return False
        room = max(b - a for a, b in zip(low, high)) / 4
        corners = np.asarray(places)[np.asarray(triangles)]
        return bool(((corners.min(axis=1) <= np.add(high, room))
                     & (corners.max(axis=1) >= np.subtract(low, room))
                     ).all(axis=1).any())

    @staticmethod
    def _too_thin_for_its_zone(name, found, coarser):
        """DP-8086. The refusal of a body no cell of the mesh lies in."""
        from foammesh.core.display_unit import format_length

        thick = (f'is about {format_length(found.thickness)} thick'
                 if found.thickness else 'is thin')
        need = (f'surface refinement level {found.level - coarser} (cells of '
                f'{format_length(found.size)})' + (
                    ' and the same feature edge level' if found.edges else '')
                if found.level is not None
                else 'a higher surface refinement level')
        return SurfaceRoleRefusal(
            name, f'it is to be a cell zone and {thick}, but the cells at its '
            f'surface are {format_length(found.cell)} (level {max(found.now - coarser, 0)}), so none of '
            'them lies in it and the zone would take the space around it',
            f'On the Refinement page give the surfaces of {name} {need}, or '
            'make the cells of the base grid smaller.', subject='Body',
            on_refinement=True)

    def _space_without(self, skin, surfaces, volume_key) -> tuple:
        """The closed body that holds every region to mesh and not the whole
        of the body of the closed surface *skin*, by name, or ``''``
        (DP-8129); and its surface when a part of the body lies in it.

        Only of a body with walls all round: what lies behind an interface
        is meshed too. A body that touches another one is left to the mesher,
        for the two may be one space.
        """
        from foammesh.core.geometry import clear_point, zone_cells

        entries = {}
        for name, row in self._bodies_of_files().items():
            entries.setdefault(row[0], []).append(surfaces.get(name))
        body = clear_point.wall_of(*skin)[0]
        for key, shown, around in self._spaces(surfaces):
            if key == volume_key or any(
                    entry is None or 'faceZone' in str(entry)
                    for entry in entries.get(key, ())):
                continue
            share = zone_cells.share_in(body, around)
            if .05 < share < 1:
                return shown, around
            if share <= .05 and self._stands_alone(body, volume_key):
                return shown, None
        return '', None

    def _stands_alone(self, body, volume_key) -> bool:
        """Does the box of the closed surface *body* meet no other body?"""
        import numpy as np

        box = np.array(body.GetBounds()).reshape(3, 2)
        room = 1e-3 * float((box[:, 1] - box[:, 0]).max())
        for key in {row[0] for row in self._bodies_of_files().values()}:
            if key == volume_key:
                continue
            other = self._body_triangles(key)
            if other is None:
                return False
            places = np.asarray(other[1])
            if ((places.min(axis=0) <= box[:, 1] + room)
                    & (places.max(axis=0) >= box[:, 0] - room)).all():
                return False
        return True

    def _spaces(self, surfaces) -> list:
        """``(key, name, outer surface)`` of each closed body with walls that
        holds every region to mesh: a duct around the flow."""
        from foammesh.core.geometry import clear_point, zone_cells

        seeds = [tuple(float(value) for value in region.vector('point'))
                 for region in self._elements('region').values()]
        if not seeds:
            return []
        walls = set()
        for name, row in self._bodies_of_files().items():
            entry = surfaces.get(name)
            if entry is not None and 'faceZone' not in entry:
                walls.add(row)
        held, built = [], self.__dict__.setdefault('_walls_built', {})
        for key, shown in sorted(walls):
            space = self._body_triangles(key)
            if space is None:
                continue
            if id(space) not in built:
                built[id(space)] = clear_point.wall_of(*space)[0]
            if zone_cells.inside(built[id(space)], seeds).all():
                held.append((key, shown, zone_cells.outer_skin(
                    built[id(space)], seeds)))
        return held

    def _zone_points_clear_of_shapes(self, surfaces) -> None:
        """Move the point that names a body's cells out of a zone it lies in.

        DP-7803. snappyHexMesh gives a cell zone the cells it reaches from
        ``insidePoint`` without crossing a face zone. The point is mostly the
        middle of the body, so a porous box over the middle held it: only the
        cells of the box were reached, they belong to the box's own zone, and
        the body's zone was left empty (measured: 0 cells of 1,184). The
        point is written where the body and no shape inside it is, and the
        move is said. A shape over the whole section leaves the body in
        parts, each of which gets a point (:meth:`_name_zone_parts`).
        """
        self._zone_parts = []
        seeded = [(name, entry) for name, entry in surfaces.items()
                  if entry.get('mode') == 'insidePoint'
                  and entry.get('cellZone') and entry.get('insidePoint')]
        if not seeded:
            return
        shapes = self._zone_shapes(surfaces)
        from foammesh.core.geometry.clear_point import (
            clear_point, other_parts)

        cut = self.__dict__.setdefault('_zone_parts_found', {})
        moved: dict = {}
        for _name, entry in seeded:
            zone, point = entry['cellZone'], tuple(
                float(value) for value in entry['insidePoint'])
            if (zone, point) not in moved:
                staged = self._staged_surfaces(named=True)
                near = [(shown, shape) for shown, shape, own in shapes
                        if own != zone]
                solids = self._zone_solids_around(
                    zone, point, surfaces, staged, self._bodies_of_files())
                # DP-8086. The duct holds the point of a body that reaches
                # through its wall, and it is where that body's cells are.
                spaces = {shown for _key, shown, _space in (
                    self._spaces(surfaces) if solids else ())}
                solids = [solid for solid in solids if solid[0] not in spaces]
                near += [(shown, shape) for shown, shape, _files in solids]
                skipped = {name for name, _shape in near} | {
                    file for _shown, _shape, files in solids
                    for file in files}
                walls = [polydata for name, polydata in staged
                         if name not in skipped]
                near = near if walls else []
                around = [shape for _shown, shape in near]
                room = self._cell_reach(point) if near else 0.0
                moved[zone, point] = near and clear_point(
                    point, around, walls, room)
                if near:
                    self._say_zone_point(zone, point, near,
                                         moved[zone, point])
                if moved[zone, point]:
                    key = (zone, moved[zone, point][0], repr(near), tuple(
                        map(id, walls)))
                    if key not in cut:
                        cut[key] = other_parts(
                            moved[zone, point][0], around, walls, room)
                    self._zone_parts += [
                        (zone, part) for part in cut[key]]
            if moved[zone, point]:
                entry['insidePoint'] = list(moved[zone, point][0])

    def _name_zone_parts(self, d: dict) -> None:
        """Give every part of a body that a zone cuts apart its cell zone.

        DP-7803. snappyHexMesh takes one inside point from each surface, and
        a porous box over the whole section of a duct leaves two spaces: the
        far one came out without a zone. For each further part a small sphere
        is written well outside the mesh. It cuts nothing; it only carries
        the point of that part. It has a face zone of its own, which stays
        empty: "in multiple zones" is a fatal error where two surfaces name
        the same one. DP-8944. The cells of a zone with walls all round are
        named in the same way.
        """
        parts = getattr(self, '_zone_parts', None)
        if not parts:
            return
        topology = self.background_topology()
        scale = float(getattr(topology, 'scale', 1) or 1)
        corners = [[float(value) * scale for value in vertex[:3]]
                   for vertex in topology.vertices]
        low, high = map(min, zip(*corners)), map(max, zip(*corners))
        low, high = list(low), list(high)
        size = math.dist(low, high)
        surfaces = d['castellatedMeshControls']['refinementSurfaces']
        taken = set(d['geometry']) | set(surfaces)
        for index, (zone, point) in enumerate(parts):
            name = stem = f'{zone}_part{index + 2}'
            suffix = 1
            while name in taken:
                name = f'{stem}_{suffix}'
                suffix += 1
            taken.add(name)
            d['geometry'][name] = {
                'type': 'searchableSphere',
                'centre': [low[0] - size * (index + 1), low[1], low[2]],
                'radius': size / 100}
            surfaces[name] = {
                'level': [0, 0], 'faceZone': name,
                'faceType': 'internal', 'cellZone': zone,
                'mode': 'insidePoint', 'insidePoint': list(point)}

    def _say_zone_point(self, zone, point, shapes, found) -> None:
        """What became of the inside point of *zone*, when anything did."""
        held = [name for name, shape in shapes if shape(point) <= 0]
        if found and found[0] == point:
            return
        if found:
            self.warn(
                'zone.inside_point.moved',
                f'The inside point of {zone} lies '
                + (f'in {" and ".join(held)}' if held else
                   'within a cell of a zone inside it')
                + ', where its other cells cannot be reached. It is written '
                f'at {place_text(found[0])}, in '
                f'{zone} and outside every body and zone in it.',
                field_id='geometry', requested=list(point),
                applied=list(found[0]))
        elif held:
            self.warn(
                'zone.inside_point.held',
                f'The inside point of {zone} lies in {" and ".join(held)}, '
                'and no place outside it was found, so the cells of '
                f'{zone} may be left without their zone. Give {zone} an '
                'inside point that lies outside every zone drawn in it.',
                field_id='geometry', requested=list(point),
                applied=list(point))

    def _cell_reach(self, point) -> float:
        """Half the diagonal of the base cell at *point*, or nothing."""
        try:
            from foammesh.core.mesh.face_clearance import (
                grid_from_topology, seed_face_clearance)

            grid = grid_from_topology(self.background_topology())
            return seed_face_clearance(point, grid, 0).cell * math.sqrt(3) / 2
        except Exception:  # noqa: BLE001 - no grid: outside it is enough
            return 0.0

    def _say_regions_in_drawn_walls(self, surfaces) -> None:
        """DP-7805. A region point left inside a box that became a wall gives
        the inside of the box, and nothing of the space around it."""
        walls = [(name, shape) for name, shape, _zone in
                 self._zone_shapes(surfaces)
                 if not (surfaces.get(shape_word(name)) or {}).get('faceZone')]
        for key, region in (self._elements('region') if walls else {}).items():
            point = tuple(float(value) for value in region.vector('point'))
            for name, shape in walls:
                if shape(point) < 0:
                    self.warn(
                        'region.point.inside_drawn_wall',
                        f'The point of region '
                        f'{self._item_value(region, "name", key)} lies inside '
                        f'{name}, which is a wall, so only the space inside '
                        f'{name} is meshed. Move the point outside it to mesh '
                        f'the space around it.', field_id='region',
                        requested=list(point), applied=list(point))

    def _say_overlapping_zones(self, surfaces) -> None:
        """DP-8866. Name two drawn cell zones that share a space.

        A cell is in one zone. MEASURED (OpenFOAM 13, boxes in both orders):
        snappyHexMesh gives the shared cells to the shape written first in
        ``geometry``, and the run, the check and the export said nothing.
        """
        from itertools import combinations

        from foammesh.core.geometry.shape_overlap import overlap

        zones = []
        bounding = self._bounding_hex6_key()
        for key, volume in self._elements('geometry').items():
            if (self._item_value(volume, 'gType') != 'volume'
                    or self._item_value(volume, 'shape')
                    not in self._CLOSED_PRIMITIVE_SHAPES
                    or bounding is not None and str(key) == str(bounding)):
                continue
            name = str(self._item_value(volume, 'name', f'volume_{key}'))
            entry = surfaces.get(shape_word(name)) or {}
            if entry.get('cellZone') and entry.get('mode') == 'inside':
                zones.append((name, self._drawn_shape(volume)))
        for (first, one), (second, other) in combinations(zones, 2):
            if overlap(one, other):
                self.warn(
                    'zone.shapes_overlap',
                    f'The cell zones {first} and {second} overlap. A cell can '
                    f'be in one cell zone only, so the cells in both are in '
                    f'{first} and are missing from {second}. If {second} '
                    f'needs them, move or resize one of the two.',
                    field_id='geometry', requested=[first, second],
                    applied=first)

    def _zone_shapes(self, surfaces) -> list:
        """``(name, distance, cell zone)`` of the drawn closed shapes whose
        surface makes faces of the mesh."""
        from functools import partial

        from foammesh.core.geometry import clear_point as measure

        found = []
        bounding = self._bounding_hex6_key()
        for key, volume in self._elements('geometry').items():
            shape = self._item_value(volume, 'shape')
            if (self._item_value(volume, 'gType') != 'volume'
                    or shape not in self._CLOSED_PRIMITIVE_SHAPES
                    or bounding is not None and str(key) == str(bounding)):
                continue
            name = str(self._item_value(volume, 'name', f'volume_{key}'))
            entry = surfaces.get(shape_word(name)) or {}
            if not entry:
                continue
            p1, p2 = (list(map(float, volume.vector(field)))
                      for field in ('point1', 'point2'))
            radius = float(self._item_value(volume, 'radius', 1.0))
            distance = (
                partial(measure.box_distance, p1, p2) if shape == 'hex'
                else partial(measure.sphere_distance, p1, radius)
                if shape == 'sphere' else partial(
                    measure.cylinder_distance, p1, p2, radius,
                    bore=self._cylinder_bore(volume)))
            found.append((name, distance, entry.get('cellZone')))
        return found

    @staticmethod
    def _zone_solids_around(zone, point, surfaces, staged,
                            bodies=None) -> list:
        """``(name, distance, surface files)`` of the imported closed bodies
        that hold *point* and lie inside the body of *zone*, not around it.

        DP-8034. *bodies* gives the body each surface file is part of (its
        key and name): one whose sides are files of their own is closed by
        all of them together. A solid with walls holds the point of the body
        around it as a zone does: no cell is left at that place.
        """
        from foammesh.core.geometry.clear_point import Solid
        from foammesh.core.geometry.moves import encloses

        def within(inner, outer):
            return all(a <= c and d <= b for a, b, c, d in zip(
                outer[0::2], outer[1::2], inner[0::2], inner[1::2]))

        own = [polydata.GetBounds() for name, polydata in staged
               if (surfaces.get(name) or {}).get('cellZone') == zone]
        at = [value for value in point for _end in range(2)]
        found, parts = [], {}
        for name, polydata in staged:
            if name in surfaces:
                key, shown = (bodies or {}).get(name, (name, name))
                parts.setdefault(key, (shown, []))[1].append((name, polydata))
        for shown, pieces in parts.values():
            entries = [surfaces[name] for name, _polydata in pieces]
            boxes = [polydata.GetBounds() for _name, polydata in pieces]
            box = [(min, max)[end % 2](item[end] for item in boxes)
                   for end in range(6)]
            if (any(entry.get('cellZone') == zone for entry in entries)
                    or not within(at, box)
                    or own and all(within(item, box) for item in own)
                    or not encloses([(polydata, None) for _name, polydata
                                     in pieces], [point])[0]):
                continue
            solid = Solid([polydata for _name, polydata in pieces])
            if solid(point) <= 0:
                found.append((shown, solid, [name for name, _p in pieces]))
        return found

    def _bodies_of_files(self) -> dict:
        """``{surface file name: (body row key, body name)}``."""
        rows = self._elements('geometry')
        keys = self._group_geometry_binding_keys()
        found = {}
        for surface in self.surfaces:
            for group in self._surface_groups(surface):
                row = self._collection_item(
                    'geometry', keys.get(group['solver_name']))
                key = None if row is None else self._item_value(row, 'volume')
                body = self._collection_item('geometry', key)
                if body is not None:
                    found[surface['name']] = (str(key), str(
                        self._item_value(body, 'name', surface['name'])))
        return found

    def shared_walls(self) -> list:
        """The solids snappyHexMesh is given, with the name each has in the
        mesh, for `shared_wall_names` (DP-8166).

        One that makes no wall of its own (an interface, a face zone) is in
        the list without a name.
        """
        import numpy as np

        from .shared_wall_names import Wall, solids_of

        entries = self._refinement_surfaces()
        keys = self._group_geometry_binding_keys()
        folder = Path(self.case_dir) / 'constant' / 'triSurface'
        drawn, walls = self._drawn_walls(), []
        rows = [self._collection_item('geometry', keys.get(
            group['solver_name'])) for surface in self.surfaces
            for group in self._surface_groups(surface)]
        if not drawn and None not in rows and len({
                self._item_value(row, 'volume') for row in rows}
                - {None}) == 1 and all(
                    self._item_value(row, 'volume') for row in rows):
            return []       # one part: nothing to read its file for
        for surface in self.surfaces:
            path = folder / str(surface.get('file') or '')
            if path.suffix.lower() != '.stl' or not path.is_file():
                continue
            solids = solids_of(path)
            entry = entries.get(surface['name']) or {}
            groups = self._surface_groups(surface)
            for group in groups:
                row = self._collection_item(
                    'geometry', keys.get(group['solver_name']))
                key = (None if row is None
                       else self._item_value(row, 'volume'))
                part = self._collection_item('geometry', key)
                for region in group['source_regions']:
                    own = [triangles for name, triangles in solids.items()
                           if region in (name, name.split(' ')[0])]
                    if not own and len(groups) == 1:
                        own = list(solids.values())
                    if not own:
                        continue
                    said = (entry.get('regions') or {}).get(
                        foam_word(region), {} if 'regions' in entry
                        else entry)
                    walls.append(Wall(
                        group['solver_name'] if said and not entry.get(
                            'faceZone') and not said.get('faceZone')
                        else None,
                        str(group['solver_name'] if row is None else
                            self._item_value(row, 'name',
                                             group['solver_name'])),
                        None if part is None else str(key),
                        np.concatenate(own), said.get('patchInfo') or {}))
        for surface, patch in drawn:
            entry = entries.get(patch) or {}
            volume = self._owning_volume(surface)
            triangles = self._drawn_triangles(volume)
            if triangles is not None and not entry.get('faceZone'):
                walls.append(Wall(
                    patch, str(self._item_value(surface, 'name', patch)),
                    str(self._item_value(surface, 'volume')), triangles,
                    entry.get('patchInfo') or {}))
        return walls

    def _drawn_triangles(self, volume):
        """The surface of a drawn box, sphere or cylinder, as triangles."""
        return self.drawn_shape_triangles(self._drawn_shape(volume))

    def _drawn_shape(self, volume) -> dict:
        """What :meth:`drawn_shape_triangles` needs of a drawn shape."""
        return {'shape': str(self._item_value(volume, 'shape')),
                **{field: [float(value) for value in volume.vector(field)]
                   for field in ('point1', 'point2')},
                'radius': float(self._item_value(volume, 'radius', 1.0)),
                'bore': self._cylinder_bore(volume)}

    def drawn_surface_levels(self) -> list:
        """``(key, volume, surface name, [minimum, maximum], is a boundary)``
        of each drawn shape whose own surface refines the mesh (DP-8859)."""
        said, self.warnings = self.warnings, []
        try:
            entries = {**self._open_primitive_refinement_surfaces(),
                       **self._closed_primitive_refinement_surfaces()}
        finally:
            self.warnings = said
        found, surfaces = [], {}
        for _key, row in self._elements('geometry').items():
            if self._item_value(row, 'gType') == 'surface':
                surfaces.setdefault(str(self._item_value(row, 'volume')), row)
        for key, row in self._elements('geometry').items() if entries else ():
            entry = entries.get(shape_word(str(self._item_value(
                row, 'name', f'volume_{key}'))))
            if (entry is None or self._item_value(row, 'gType') != 'volume'
                    or self._item_value(row, 'shape')
                    not in self._DRAWN_SHAPES):
                continue
            surface = surfaces.get(str(key))
            found.append((str(key), row, '' if surface is None else str(
                self._item_value(surface, 'name', '')),
                [int(level) for level in entry['level']],
                not entry.get('faceZone')))
        return found

    @staticmethod
    def drawn_shape_triangles(drawn: dict, reach: float = 0.0):
        """The triangles of the shape *drawn*; ``None`` of one with none. A
        plane has no end: a square *reach* to each side stands for it."""
        import numpy as np

        from foammesh.core.geometry.annulus import _frame, annulus_triangles
        from foammesh.core.geometry.touching_walls import triangles_of

        shape, radius, bore = (
            drawn[key] for key in ('shape', 'radius', 'bore'))
        one, two = (np.array(drawn[key], dtype=float)
                    for key in ('point1', 'point2'))
        if shape in ('hex', 'hex6'):            # DP-8859
            from vtkmodules.vtkFiltersSources import vtkCubeSource

            source = vtkCubeSource()
            source.SetBounds(*np.stack([
                np.minimum(one, two), np.maximum(one, two)], 1).reshape(-1))
        elif shape == 'sphere':
            from vtkmodules.vtkFiltersSources import vtkSphereSource

            source = vtkSphereSource()
            source.SetCenter(*one)
            source.SetRadius(radius)
            source.SetThetaResolution(64)
            source.SetPhiResolution(64)
        elif shape == 'cylinder' and (one != two).any():
            if bore > 0:
                return np.array(annulus_triangles(
                    one, two, radius, bore), dtype=float).reshape(-1, 3, 3)
            across, up = np.array(_frame(one, two), dtype=float)
            turn = np.linspace(0.0, 2.0 * np.pi, 65)[:, None]
            rim = radius * (np.cos(turn) * across + np.sin(turn) * up)
            rim[-1] = rim[0]
            a, b = one + rim[:-1], one + rim[1:]
            c, d = two + rim[:-1], two + rim[1:]
            first, last = (np.broadcast_to(end, a.shape)
                           for end in (one, two))
            return np.concatenate([np.stack(corners, 1) for corners in (
                (a, b, d), (a, d, c), (first, b, a), (last, c, d))])
        elif shape == 'plate':
            sides = [np.where(np.arange(3) == axis, two, 0.0)
                     for axis in range(3) if two[axis]]
            if len(sides) != 2:
                return None
            a, b = one + sides[0], one + sides[1]
            return np.array([(one, a, a + sides[1]), (one, a + sides[1], b)])
        elif shape in ('disk', 'plane') and two.any():
            wide = radius if shape == 'disk' else reach
            if wide <= 0:
                return None
            across, up = np.array(_frame(one * 0, two), dtype=float)
            turn = np.linspace(0.0, 2.0 * np.pi, 65 if shape == 'disk'
                               else 5)[:, None]
            rim = one + wide * (np.cos(turn) * across + np.sin(turn) * up)
            return np.stack([np.broadcast_to(one, rim[1:].shape),
                             rim[:-1], rim[1:]], 1)
        else:
            return None
        source.Update()
        return triangles_of(source.GetOutput())

    def surface_role_refusals(self, prepared_geometry=None,
                              seed=None) -> list:
        """Every :class:`SurfaceRoleRefusal` the dictionaries would meet.

        DP-6071. The surface roles are lowered here exactly as
        :meth:`_refinement_surfaces` lowers them for ``snappyHexMesh``, but
        nothing is written: each refusal is collected instead of raised, so
        the pre-flight (``surface_capabilities.gate``) and the stage report
        name what the run would refuse, with the run's own reason and remedy.
        *prepared_geometry* (the prepared revision, as an object or as its
        mapping) gives the surface files the dictionaries would stage; without
        it only the relations, which need no file, are judged. Anything other
        than a surface-role refusal is left to the run that meets it.
        *seed* is where the run puts the region of a case with none.
        """
        self._dry_pass = True
        self._seed_to_be = seed
        if prepared_geometry is not None:
            self.prepared_geometry = prepared_geometry
            self.surfaces = staged_surface_plan(prepared_geometry)
            self.surfaces = self._apart_by_role()
        refusals: list = []
        try:
            intent = self._surface_intent()
        except SurfaceRoleRefusal as refusal:
            return [refusal]
        except Exception:  # noqa: BLE001 - not a surface-role answer
            return []
        try:
            refusals.extend(self._unbuildable_relations(intent, warn=False))
        except Exception:  # noqa: BLE001
            pass
        if prepared_geometry is None:
            return refusals
        if self._bindings_of_a_dry_pass(intent) is None:
            return refusals         # the run says why, by itself
        entries = self._dry_refinement_entries(intent, refusals)
        for shapes in (self._open_primitive_refinement_surfaces,
                       self._closed_primitive_refinement_surfaces):
            try:
                shapes()
            except SurfaceRoleRefusal as refusal:
                refusals.append(refusal)
            except Exception:  # noqa: BLE001
                pass
        try:
            self._take_the_box_of(prepared_geometry)
            refusals.extend(self._faces_open_to_the_block(intent))
            refusals.extend(self._zone_bodies_out_of_reach(entries))
            refusals.extend(self._zones_with_walls_all_round(entries))
        except Exception as error:  # noqa: BLE001 - the run says it itself
            logger.info('the zone bodies were not judged: %s', error)
        return refusals

    def _bindings_of_a_dry_pass(self, intent) -> tuple | None:
        try:
            return (self._group_geometry_bindings(),
                    self._group_geometry_binding_keys(), intent,
                    self._omitted_interface_sides(intent))
        except Exception:  # noqa: BLE001 - the run says why, by itself
            return None

    def _dry_refinement_entries(self, intent, refusals) -> dict:
        """The ``refinementSurfaces`` entries, with nothing written: what is
        refused is added to *refusals*."""
        given, entries = self._bindings_of_a_dry_pass(intent), {}
        for surface in self.surfaces if given else ():
            try:
                self._surface_angle(surface)              # DP-9045
                entry = self._surface_refinement_entry(surface, *given)
                if entry is not None:
                    entries[surface['name']] = entry
            except SurfaceRoleRefusal as refusal:
                refusals.append(refusal)
            except Exception:  # noqa: BLE001
                continue
        return entries

    def _take_the_box_of(self, prepared_geometry) -> None:
        """Measure the grid over the prepared geometry, as the run does: a
        dry pass is made with the unit box."""
        manifest = (prepared_geometry.get('manifest')
                    if isinstance(prepared_geometry, dict)
                    else getattr(prepared_geometry, 'manifest', None)) or {}
        boxes = [source.get('bbox') for source in manifest.get('sources') or ()
                 if isinstance(source, dict)]
        if boxes and all(box and len(box) == 6 for box in boxes):
            from foammesh.core.geometry import BBox

            self.bbox = BBox(*((min, max)[end % 2](
                float(box[end]) for box in boxes) for end in range(6)))

    def _surface_refinement_entry(self, surface, bindings, binding_keys,
                                  intent, omitted):
        """The ``refinementSurfaces`` entry of one staged surface file, or
        ``None`` when nothing of it is snapped (DP-6071: split out of
        :meth:`_refinement_surfaces` so a dry pass can judge each file)."""
        groups = self._surface_groups(surface)
        group_entries = {}
        if all(binding_keys.get(group['solver_name']) in omitted
               for group in groups):
            return None
        for group in groups:
            if binding_keys.get(group['solver_name']) in omitted:
                # The neighbour side of a non-conformal interface: on
                # snappy the owner side's baffle makes both patches, and
                # a second surface on the same faces would compete for
                # them. Only a surface of its own can be left out.
                if len(groups) > 1:
                    raise SurfaceRoleRefusal(
                        group['solver_name'],
                        'it is the neighbour side of a non-conformal '
                        'interface and shares its surface file with '
                        'other surfaces, so it cannot be left out of the '
                        'snappyHexMesh surfaces on its own',
                        # DP-8309. By hand a conformal pair of two surfaces
                        # is refused as well; Automatic cuts them into one.
                        'Make the interface conformal with Automatic, which '
                        'cuts the shared part out of both, or import this '
                        'surface from a file of its own.')
                continue
            geometry, refinement = self._surface_refinement(group, bindings)
            minimum = maximum = 0
            if refinement is not None:
                levels = self._item_element(refinement, 'surfaceRefinement')
                minimum = int(self._item_value(
                    levels, 'minimumLevel', 0))
                maximum = int(self._item_value(
                    levels, 'maximumLevel', minimum))
            if minimum > maximum:
                # DP-575: OF13 refinementSurfaces.C refuses this at launch
                # ("Illegal level specification"); say it here, by name.
                name = self._item_value(refinement, 'groupName') or 'a surface group'
                raise ValueError(
                    f'surface refinement group {name}: minimum level '
                    f'{minimum} is above maximum level {maximum}')
            entry: dict[str, object] = {'level': [minimum, maximum]}
            # C31-08. Gap refinement, in Foundation 13's own terms. The
            # case-wide `castellation/gapLevelIncrement` was already
            # written into castellatedMeshControls, but v13 reads the same
            # key again on each surface -- and again inside each `regions`
            # entry -- and that per-surface value is the one a user needs:
            # a narrow seal between two walls wants more levels than the
            # farfield does. `refinementSurfaces.C:100-110, 160-168` reads
            # it with `lookupOrDefault(..., gapLevelIncrement)`, so leaving
            # it unset here is exactly "inherit the case value".
            increment = self._item_value(refinement, 'gapLevelIncrement')
            if increment is not None and str(increment).strip() != '':
                increment = int(increment)
                if increment < 0:
                    raise ValueError(
                        f'gap level increment for {group["solver_name"]} '
                        f'must not be negative; Foundation 13 rejects a '
                        f'negative levelincrement outright')
                entry['gapLevelIncrement'] = increment
            # C31-11. Extra refinement where the surface meets the base
            # grid at a shallow angle. ``refinementSurfaces.C:141`` reads
            # it per surface with ``readIfPresent``, and
            # ``snappyRefineDriver.C:1005`` hands it to the baffle removal
            # pass. Unset leaves the key out, so v13 keeps its own
            # ``-great`` sentinel and the pass does nothing.
            self._add_perpendicular_angle(entry, refinement, group)
            # Plan 49 SR4. What the faces become is the surface's role in
            # the SR1 store, not its legacy ``cfdType`` or the two
            # interface switches (DP-5760..5764, DP-5780..5791).
            entry.update(self._lower_role(
                group, geometry, refinement,
                binding_keys.get(group['solver_name']), intent))
            # C31-11. ``patchInfo`` is handed straight to
            # ``polyPatch::New`` (``meshRefinement.C:1947``), so this is
            # the patch group the meshed patch joins.
            self._add_patch_groups(entry, refinement, group)
            # R141. One entry per solid the group covers, not one per
            # group: a merged wall's second solid was reaching snappy with
            # no refinement entry of its own, so `wall_bore` came out at
            # base level (1,080 faces) against 9,708 for the refined
            # `wall_shell` beside it.
            for region in (group.get('source_regions') or
                           (group['source_region'],)):
                group_entries[foam_word(region)] = dict(entry)
        if not group_entries:
            return None
        if len(group_entries) == 1:
            return next(iter(group_entries.values()))
        return self._regions_entry(surface, group_entries)

    # -- Plan 49 SR4: the surface roles, lowered to snappyHexMesh ---------- #

    #: The ``refinementSurfaces`` keys OpenFOAM 13 reads per *surface* only
    #: (``surfaceZonesInfo(surface, dict)``, ``refinementSurfaces.C:130``).
    #: Inside a ``regions`` entry they are read by nothing (DP-5850).
    _SURFACE_ONLY_KEYS = ('faceZone', 'cellZone', 'faceType', 'mode',
                          'insidePoint', 'cellZoneInside')

    def _surface_intent(self):
        """The SR1 model of this project, with its periodic pairs measured.

        Plan 49 SR3. A pair whose verdict is stale (the transform, a side or
        the prepared geometry changed since it was measured) is measured
        again on the prepared geometry before it is written, on the copy the
        writer reads; the verdicts are remembered for this builder, so the
        several readers of one generation measure each pair once.
        """
        from foammesh.core.geometry.periodic_relations import (
            verify_periodic_relations)
        from .surface_roles import effective_intent

        intent = effective_intent(self.db)
        relations = intent.relations
        cache = self.__dict__.setdefault('_periodic_verdicts', {})
        for relation in relations.values():
            if isinstance(relation, dict) and                     str(relation.get('relationId') or '') in cache:
                relation.update(cache[str(relation['relationId'])])
        prepared = self.prepared_geometry
        if prepared is not None and not isinstance(prepared, dict):
            to_dict = getattr(prepared, 'to_dict', None)
            prepared = to_dict() if callable(to_dict) else None
        verify_periodic_relations(intent.document, prepared)
        for relation in relations.values():
            if isinstance(relation, dict) and relation.get('verificationKey'):
                cache[str(relation.get('relationId') or '')] = {
                    field: relation.get(field) for field in (
                        'verification', 'verificationReason',
                        'verificationKey')}
        return intent

    @staticmethod
    def _surface_label(row, group) -> str:
        name = ''
        if isinstance(row, dict):
            name = str(row.get('name') or '').strip()
        return name or str(group.get('solver_name') or '?')

    def _refuse_unbuildable_relations(self, intent) -> None:
        """Refuse a relation the snappy route cannot build, before writing.

        Plan 49 D7. An unresolved relation (a side deleted or replaced, the
        regions not recorded, a periodic pair with no transform, a legacy
        pair whose sides name no surface) blocks the run with the reason the
        model recorded. A conformal relation between two *separate* surfaces
        has no snappy construction: one mesh is cut by one surface, so the
        contact is one shared surface (the Split interfaces shape) or a
        non-conformal interface coupled after the region split.
        """
        for refusal in self._unbuildable_relations(intent):
            raise refusal

    def _unbuildable_relations(self, intent, *, warn: bool = True):
        """Each relation refusal of :meth:`_refuse_unbuildable_relations`,
        in its order (DP-6071: the dry pass collects them all)."""
        from foammesh.db import surface_intent as model
        from .surface_roles import relation_label

        for key, relation in sorted(intent.relations.items(),
                                    key=lambda item: str(item[0])):
            if not isinstance(relation, dict):
                continue
            label = relation_label(relation, f'relation {key}')
            kind = model._text(relation.get('kind'))
            if model._text(relation.get('state')) == model.UNRESOLVED:
                yield SurfaceRoleRefusal(
                    label, model._text(relation.get('stateReason'))
                    or 'the relation is unresolved',
                    'Repair the relation: its two surfaces, its regions and '
                    'its transform.', subject='Relation')
                continue
            if kind == model.CONFORMAL and not model._flag(
                    relation.get('sharedSurface'))                     and not model.coincident_sides(relation)                     and self._zone_interface(intent, relation) is None:
                yield SurfaceRoleRefusal(
                    label, 'a conformal interface between two separate '
                    'surfaces cannot be built: snappyHexMesh cuts one mesh, '
                    'so a conformal contact is one surface shared by both '
                    'regions',
                    'Use one shared surface for the contact (Split '
                    'interfaces makes it), or make the interface '
                    'non-conformal.', subject='Relation')
        yield from self._dropped_wall_refusals(intent)
        # Plan 49 SR3/SR4 (DP-5791). The periodic pairs, read through their
        # one adapter: a pair measured not to match under its transform is
        # refused with the measurement; one that could not be measured is
        # said, and coupled, since createNonConformalCouples checks it again.
        for pair in model.periodic_pairs(intent.document):
            label = pair['name'] or pair['relationId'] or 'periodic pair'
            if pair['state'] != model.VALID:
                yield SurfaceRoleRefusal(
                    label, pair['stateReason'] or 'the pair is unresolved',
                    'Repair the pair: its two sides and its transform.',
                    subject='Periodic pair')
                continue
            if pair['verification'] == 'failed':
                yield SurfaceRoleRefusal(
                    label, 'its two sides do not match under its transform: '
                    + (pair['verificationReason'] or 'measured on the '
                       'prepared geometry'),
                    'Correct the transform or the sides of the pair.',
                    subject='Periodic pair')
                continue
            if pair.get('statedForm') == model.FORM_CONFORMAL:
                # DP-6678. Nothing is faked: a pair set conformal is not
                # built non-conformal behind the person's back.
                yield SurfaceRoleRefusal(
                    label, 'it is set conformal, and snappyHexMesh cuts and '
                    'snaps each side of the pair on its own, so the faces of '
                    'the two sides do not match',
                    'Set the form to non-conformal, or mesh the case with '
                    'Gmsh.', subject='Periodic pair')
                continue
            if warn and pair['verification'] == 'unverified':
                self.warn(
                    'periodic_pair_unverified',
                    f'Periodic pair {label} was not measured '
                    f'({pair["verificationReason"] or "no verdict"}); '
                    'OpenFOAM checks the match when the '
                    'export couples it.', field_id=pair['relationId'])

    #: DP-7561. ``share_off`` of the sides already measured, by the prepared
    #: revision and the surfaces: the page asks again at every change.
    _share_off_cache: dict = {}

    def _dropped_wall_refusals(self, intent):
        """Refuse an interface one of whose sides has walls of its own.

        DP-7561. Of a non-conformal pair the owner side is cut and the
        neighbour left out, since both lie on the same faces. A neighbour
        that lies there only in part took its other walls out of the mesh
        with it, and its region filled the background box around the model.
        The rest of an owner that lies there only in part was no wall either:
        cells were kept on both sides of it. A pair whose triangles cannot be
        read is left as it was.
        """
        from foammesh.db import surface_intent as model

        from .surface_roles import relation_label

        lies_on: dict[tuple, set] = {}
        labels = {}
        for key, relation in sorted(intent.relations.items(),
                                    key=lambda item: str(item[0])):
            if not isinstance(relation, dict) \
                    or model._text(relation.get('state')) != model.VALID:
                continue
            zone = self._zone_interface(intent, relation)
            if zone is not None:
                kept, side = zone.zone_surface, zone.parent_surface
            elif model._text(relation.get('kind')) == model.NON_CONFORMAL:
                kept = relation.get('ownerSurface')
                side = relation.get('neighbourSurface')
            else:
                continue
            if None in (kept, side) or str(kept) == str(side):
                continue
            # One side may meet several bodies, each a pair of its own.
            pairs = [((str(side), True), str(kept))]
            if zone is None:
                pairs.append(((str(kept), False), str(side)))
            for held, other in pairs:
                lies_on.setdefault(held, set()).add(other)
                labels.setdefault(held, relation_label(
                    relation, f'relation {key}'))
        if not lies_on:
            return
        from foammesh.core.geometry.touching_walls import (
            OFF_SHARE, SPLIT_THE_CONTACT)

        told = set()
        for (side, left_out), kept in sorted(
                lies_on.items(), key=lambda item: (not item[0][1], item[0])):
            if labels[side, left_out] in told:
                continue
            share = self._share_off(intent, side, sorted(kept))
            if share is None or share <= OFF_SHARE:
                continue
            told.add(labels[side, left_out])
            name = self._surface_label(intent.row(side), {})
            others = ', '.join(self._surface_label(intent.row(key), {})
                               for key in sorted(kept))
            if share >= 1.0 - 1e-9:
                # DP-8253. Up to 1.1.18 such walls were paired by Automatic.
                yield SurfaceRoleRefusal(
                    labels[side, left_out],
                    f'{name} and {others} are paired as an interface, but '
                    'they do not lie on each other',
                    f'Choose the wall that touches {others} as its partner on '
                    'the Geometry page, or make both external boundaries.',
                    subject='Relation')
                continue
            yield SurfaceRoleRefusal(
                labels[side, left_out],
                (f'snappyHexMesh cuts {others} and leaves {name} out, but '
                 f'{name} lies on it only in part: {share:.0%} of it would '
                 'be missing from the mesh') if left_out else
                (f'snappyHexMesh makes all of {name} the interface, but it '
                 f'touches {others} only in part: {share:.0%} of it would no '
                 'longer be a wall'),
                SPLIT_THE_CONTACT,
                subject='Relation')

    def _share_off(self, intent, side, kept):
        """How much of surface *side* lies off the *kept* ones, or ``None``
        when their triangles cannot be read (DP-7561)."""
        import numpy as np

        from foammesh.core.geometry.interface_contact import (
            face_triangles, group_manifest_of, prepared_in_full)
        from foammesh.core.geometry.touching_walls import share_off

        prepared = prepared_in_full(self.prepared_geometry)
        if not prepared:
            return None
        uuids = [str((intent.row(key) or {}).get('patchUuid') or '')
                 for key in (side, *kept)]
        reference = prepared.get('reference') or {}
        revision = (str(reference.get('root') or ''), str(
            group_manifest_of(prepared).get('prepared_revision_id')
            or reference.get('revision_id') or ''))
        cache = CaseBuilder._share_off_cache
        if any(revision) and (revision, *uuids) in cache:
            return cache[(revision, *uuids)]
        try:
            read = [face_triangles(prepared, uuid)[0] for uuid in uuids]
            share = (None if any(item is None for item in read) else
                     share_off(read[0], np.concatenate(read[1:])))
        except (OSError, ValueError, TypeError) as error:
            logger.info('interface side not measured: %s', error)
            return None
        if any(revision):
            if len(cache) > 200:
                cache.clear()
            cache[(revision, *uuids)] = share
        return share

    def _zone_interface(self, intent, relation):
        """The cell-zone interface *relation* is, or ``None``.

        DP-6678. A body typed Cell zone that is no region of the mesh (a
        rotating or a porous body) lies inside a region, and its interface
        to that region is cut as internal faces around its cell zone, in
        both forms: ``faceZone`` + ``cellZone`` from the body's own surface,
        the region's side of the contact left out. The export splits the
        faces into the pair of patches when the form is non-conformal
        (``core.import_export.zone_split``).
        """
        if not isinstance(relation, dict):
            return None
        found = getattr(intent, '_zone_interfaces', None)
        if found is None:
            from foammesh.core.geometry.zone_bodies import zone_interfaces

            try:
                found = {item.relation_id: item for item in zone_interfaces(
                    intent.document, getattr(self, 'case_dir', None))}
            except Exception:  # noqa: BLE001 - read as plain interfaces
                found = {}
            try:
                intent._zone_interfaces = found
            except AttributeError:
                pass
        return found.get(str(relation.get('relationId') or ''))

    #: DP-8943. The name end of the file a cut one is cut from, and of the
    #: pieces of it.
    WHOLE_SUFFIX = '_whole'

    def _zone_face_rows(self, intent) -> dict:
        """``{body row key: its surfaces that bound its cell zone inside the
        mesh}`` of the imported bodies typed Cell zone."""
        from foammesh.db import surface_intent as model

        rows = intent.document.get('geometry') or {}
        found = {}
        for key, row in rows.items():
            if not (model._is_surface(row) and row.get('path')):
                continue
            volume = model._text(row.get('volume'))
            role = intent.role(key)
            zones = [item.zone_volume for item in (
                self._zone_interface(intent, item)
                for item in intent.relations_of(key)) if item is not None
                ] if role == model.NON_CONFORMAL else []
            if zones and volume not in zones:
                # DP-8960. A surface of two solids is a row of the other one.
                volume = zones[0]
            body = rows.get(volume)
            if (isinstance(body, dict)
                    and model._text(body.get('cfdType')) == 'cellZone'
                    and (role == model.INTERNAL or zones)):
                found.setdefault(volume, []).append(
                    str(key))
        return found

    def _sheet_rows(self, intent) -> dict:
        """``{surface row key: its body's row key}`` of the jump surfaces
        and internal faces that share a file with other surfaces and carve no
        cell zone.

        DP-9085. A jump surface on one face of an imported body was refused:
        "it shares the surface file with surfaces of another role", and no
        page cuts one face out of a body.
        """
        from foammesh.db import surface_intent as model

        rows = intent.document.get('geometry') or {}
        zoned = {key for faces in self._zone_face_rows(intent).values()
                 for key in faces}
        files = [model._text(row.get('geometryId')) for row in rows.values()
                 if model._is_surface(row) and row.get('path')]
        return {str(key): model._text(row.get('volume'))
                for key, row in rows.items()
                if model._is_surface(row) and row.get('path')
                and intent.role(key) in model.ZONE_FACE_ROLES
                and str(key) not in zoned
                and files.count(model._text(row.get('geometryId'))) > 1}

    def _judged_zone(self, intent, what, volume, faces):
        """What ``zone_faces`` says of a body, measured once for as long as
        the shapes, the region points and the faces are the same."""
        from foammesh.core.geometry import zone_faces

        document = intent.document
        rows = document.get('geometry') or {}
        known = (what, str(volume), tuple(sorted(faces)),
                 self._held_triangles(rows), json.dumps(
                     [document.get('region'), document.get('baseGrid'),
                      document.get('surfaceRelations'),
                      (document.get('gmsh') or {}).get('farfield')],
                     sort_keys=True, default=str))
        cache = CaseBuilder._open_faces_cache
        if known not in cache:
            if len(cache) > 50:
                cache.clear()
            cache[known] = (
                zone_faces.outer_walls(self.db, document, volume)
                if what == 'walls' else zone_faces.zone_contacts(
                    self.db, document, volume, faces))
        return cache[known]

    def _zone_contacts(self, intent) -> list:
        """``(body row key, faces, left out, in part, past)`` of each."""
        found = []
        asked = [*self._zone_face_rows(intent).items(), *(
            (volume, [key]) for key, volume
            in self._sheet_rows(intent).items() if volume)]
        for volume, faces in asked:
            try:
                found.append((volume, faces, *self._judged_zone(
                    intent, 'contacts', volume, faces)))
            except Exception as error:  # noqa: BLE001 - as drawn
                logger.info('what touches %s was not read: %s', volume, error)
        return found

    def _zone_faces_in_part(self, intent) -> list:
        """The refusals of the contacts of a zone body that cannot be cut."""
        from foammesh.core.geometry.touching_walls import SPLIT_THE_CONTACT

        refused, sheets = [], self._sheet_rows(intent)
        said = set()
        for volume, faces, left, partly, past in self._zone_contacts(intent):
            twins = [key for key in left if key in sheets
                     and faces[0] in sheets and key not in said]
            if twins:
                # DP-9085. One wall of two solids makes one pair.
                said.update(faces)
                refused.append(SurfaceRoleRefusal(
                    ', '.join(self._surface_label(intent.row(key), {})
                              for key in (*faces, *twins)),
                    'they are one wall, the face two solids share, and each '
                    'of them is set as a face inside the mesh',
                    'Keep the role on one of them and make the other an '
                    'external boundary; it is left out of the mesh.'))
                continue
            if not partly and not past:
                continue
            name = str(intent.row(volume).get('name'))
            inner = self._surface_label(intent.row(faces[0]), {})
            refused.append(SurfaceRoleRefusal(
                ', '.join(self._surface_label(intent.row(key), {})
                          for key in partly or past),
                (f'it lies on {inner}, a face inside the mesh, only in part'
                 if faces[0] in sheets else
                 f'it lies on a face of {name}, which is a cell zone, only in '
                 'part') if partly else
                f'it is an internal face of {name}, and only a part of it '
                'lies on another body',
                SPLIT_THE_CONTACT))
        return refused

    def _whole_files(self) -> list:
        """The names of the files the pieces of :meth:`_apart_by_role` are
        cut from."""
        return list(dict.fromkeys(
            f"surface_{surface['geometry_id']}{self.WHOLE_SUFFIX}"
            for surface in self.surfaces if surface.get('piece')))

    def _apart_by_role(self) -> tuple:
        """``self.surfaces`` with the zone faces in files of their own.

        DP-8943. snappyHexMesh makes one face zone of a surface file and
        leaves out whole files only. The faces of a cell zone that share a
        file with walls, and the walls of a neighbour that lie on them, were
        refused; each becomes a file of its own here. Every other file stays
        as it is. DP-9085. So does each jump surface or internal face that
        shares a file.
        """
        try:
            intent = self._surface_intent()
            contacts = self._zone_contacts(intent)
            sheets = self._sheet_rows(intent)
            if not contacts and not sheets:
                return self.surfaces
            keys = self._group_geometry_binding_keys()
        except Exception as error:  # noqa: BLE001 - said when it is written
            logger.info('the zone faces were not read: %s', error)
            return self.surfaces
        kind = {}
        for volume, faces, left, _partly, _past in contacts:
            kind.update(dict.fromkeys(left, 'left_out'))
            kind.update(dict.fromkeys(faces, f'zone{volume}'))
        # DP-9085. A face zone of its own each: a jump surface is one pair.
        kind.update((key, f'sheet{key}') for key in sheets)
        found = []
        for surface in self.surfaces:
            pieces = {}
            if Path(str(surface['file'])).suffix.lower() == '.stl':
                for group in surface.get('groups') or ():
                    name = group.get('solver_name') if isinstance(
                        group, dict) else group
                    pieces.setdefault(kind.get(keys.get(name)), []).append(
                        group)
            if len(pieces) < 2:
                found.append({**surface, 'left_out': True}
                             if 'left_out' in pieces else surface)
                continue
            for name, groups in pieces.items():
                stem = surface['name'] + (f'_{name}' if name else '')
                found.append({**surface, 'name': stem, 'file': f'{stem}.stl',
                              'groups': tuple(groups), 'piece': True,
                              **({'left_out': True} if name == 'left_out'
                                 else {})})
        return tuple(found)

    def spaces_of_the_zones(self) -> list[set]:
        """The body rows that are one space of the mesh: each cell zone with
        the bodies its faces open it to (DP-8943), and the bodies an
        interface joins (DP-8960)."""
        from foammesh.core.geometry import zone_faces
        from foammesh.db import surface_intent as model

        intent = self._surface_intent()
        spaces = [{str(volume), *(str(intent.row(key).get('volume'))
                                  for key in left)}
                  for volume, _faces, left, _partly, _past
                  in self._zone_contacts(intent)]
        for key, row in (intent.document.get('geometry') or {}).items():
            if model._text(row.get('gType')) == 'volume':
                spaces += [{str(model.region_key(relation[side])) for side in (
                    'ownerRegion', 'neighbourRegion')} for relation in
                    zone_faces.interfaces_of(intent.document, key).values()]
        found: list[set] = []
        for space in spaces:
            apart = [other for other in found if not other & space]
            found = [*apart, space.union(*(
                other for other in found if other & space))]
        return [space for space in found if len(space) > 1]

    def _write_pieces(self, tri_surface, records) -> list:
        """Cut the staged files where :meth:`_apart_by_role` asks for it.
        Returns the *records* of the files there are then."""
        whole = {str(record['geometry_id']): record for record in records}
        self.surfaces = self._apart_by_role()
        blocks, written = {}, []
        for surface in self.surfaces:
            record = whole[str(surface['geometry_id'])]
            if not surface.get('piece'):
                written.append({**record, 'left_out': True}
                               if surface.get('left_out') else record)
                continue
            if record['file'] not in blocks:
                source = tri_surface / record['file']
                blocks[record['file']] = _stl_solid_blocks(source)
                shutil.copy2(source, tri_surface / (
                    f"{record['name']}{self.WHOLE_SUFFIX}.stl"))
            destination = tri_surface / surface['file']
            temporary = destination.with_suffix('.stl.tmp')
            names = {str(name) for group in self._surface_groups(surface)
                     for name in group['source_regions']}
            with temporary.open('wb') as stream:
                for name, parts in blocks[record['file']].items():
                    if name in names or name.split(' ')[0] in names:
                        for block in parts:
                            stream.write(block)
            replace_retrying(temporary, destination)
            written.append({
                **record, 'name': surface['name'], 'file': surface['file'],
                'path': str(destination), 'sha256': _sha256_file(destination),
                'bytes': destination.stat().st_size,
                'groups': surface['groups'], 'piece': True,
                **({'left_out': True} if surface.get('left_out') else {})})
        return written

    def _refuse_pieces_of_other_roles(self) -> None:
        """A surface that became, or no longer is, a face of a zone after the
        files were cut (DP-8943)."""
        staged, whole = self.surfaces, {}
        for surface in staged:
            if not surface.get('piece'):
                whole[surface['name']] = surface
                continue
            name = f"surface_{surface['geometry_id']}"
            held = whole.setdefault(name, {
                **surface, 'name': name, 'file': f'{name}.stl', 'groups': ()})
            held['groups'] += tuple(surface['groups'])
            held['piece'] = held['left_out'] = False

        def cut(surfaces):
            return {surface['name']: sorted(
                group['solver_name'] for group in self._surface_groups(
                    surface)) for surface in surfaces if surface.get('piece')}

        self.surfaces = tuple(whole.values())
        asked = self._apart_by_role()
        self.surfaces = staged
        if cut(asked) != cut(staged):
            raise ValueError(
                'The surfaces inside the mesh were changed after the surfaces '
                'of this mesh were written. Run Base grid again first.')

    def _omitted_interface_sides(self, intent) -> set:
        """Row keys of the non-conformal neighbour sides snappy leaves out,
        and of the walls that lie on the faces of a cell zone (DP-8943)."""
        from foammesh.db import surface_intent as model

        omitted = set()
        for _volume, _faces, left, _partly, _past in self._zone_contacts(
                intent):
            omitted.update(left)
        for relation in intent.relations.values():
            if not isinstance(relation, dict):
                continue
            zone = self._zone_interface(intent, relation)
            if zone is not None:
                # DP-6678. The body's own surface carves its cell zone; the
                # region's side lies on the same faces and is left out.
                if model._text(relation.get('state')) == model.VALID                         and zone.parent_surface != zone.zone_surface:
                    omitted.add(str(zone.parent_surface))
                continue
            if model.coincident_sides(relation)                     and model._text(relation.get('state')) == model.VALID:
                # DP-6718. The owner side is the one shared surface of the
                # conformal contact; the neighbour lies on the same faces.
                omitted.add(str(relation.get('neighbourSurface')))
                continue
            if model._text(relation.get('kind')) != model.NON_CONFORMAL:
                continue
            if model._text(relation.get('state')) != model.VALID:
                continue
            neighbour = relation.get('neighbourSurface')
            if neighbour is not None:
                omitted.add(str(neighbour))
        return omitted

    @staticmethod
    def _valid_relation(intent, key, kind):
        from foammesh.db import surface_intent as model

        for relation in intent.relations_of(key):
            if (model._text(relation.get('kind')) == kind
                    and model._text(relation.get('state')) == model.VALID):
                return relation
        return None

    def _lower_role(self, group, geometry, refinement, key, intent) -> dict:
        """The ``refinementSurfaces`` keys one group's role is written as.

        ======================  ==========================================
        role                    snappyHexMesh
        ======================  ==========================================
        external boundary       ``patchInfo { type <mesh patch type>; }``
        internal face           ``faceZone``, ``faceType internal``
        jump surface            as an internal face (split at export)
        blocking baffle         ``faceZone``, ``faceType baffle``,
                                ``patchInfo { type wall; }`` -- a wall pair
        conformal interface     one shared surface carving the cell zone of
                                one region: ``faceZone`` + ``cellZone``;
                                the region split makes the mappedWall pair
        non-conformal           owner side: ``faceZone``, ``faceType
        interface               baffle``, ``patchInfo { type patch; }``;
                                coupled after the region split by
                                ``createNonConformalCouples`` (export)
        ======================  ==========================================

        Anything else is refused with the surface, the reason and the remedy.
        """
        from foammesh.db import surface_intent as model

        row = intent.row(key)
        label = self._surface_label(row, group)
        if row is None:
            # A prepared group with no configuration row: an external
            # boundary of the purpose the preparation gave it.
            return {'patchInfo': {'type': self._external_patch_type(
                label, category=group.get('category'), patch_type=None,
                inferred=True)}}
        role = intent.role(key)
        if role is None or intent.state(key) == model.UNRESOLVED:
            raise SurfaceRoleRefusal(
                label, intent.issue(key) or 'it has no role',
                'Set it in the surface settings, then mesh again.')
        name = group['solver_name']
        if role == model.EXTERNAL:
            # A purpose read from the name (at migration, or here for a row
            # never assessed) is the one the preparation recorded on the
            # group; an authored one is the row's own.
            inferred = (intent.origin(key) not in model.STATED_ORIGINS
                        or str(key) in intent.assessed_here)
            category = (group.get('category') if inferred else
                        model._text(row.get('boundaryCategory'))
                        or group.get('category'))
            patch_type = None if inferred else model._text(
                row.get('meshPatchType'))
            return {'patchInfo': {'type': self._external_patch_type(
                label, category=category, patch_type=patch_type,
                inferred=inferred)}}
        if role in model.ZONE_FACE_ROLES:
            # DP-6678 (R19). A jump surface is meshed exactly as an internal
            # face; the export splits its face zone into a pair of patches.
            return {'faceZone': name, 'faceType': 'internal',
                    **self._internal_face_cell_zone(
                        role, group, geometry, refinement, row)}
        if role == model.BAFFLE:
            # DP-5760/DP-5784. An impermeable sheet: both sides walls, no
            # coupling of any kind (SR0 probe 3: zero flux through it).
            return {'faceZone': name, 'faceType': 'baffle',
                    'patchInfo': {'type': 'wall'}}
        if role == model.CONFORMAL:
            relation = self._valid_relation(intent, key, model.CONFORMAL)
            if relation is None:
                raise SurfaceRoleRefusal(
                    label, 'a conformal region interface needs its relation',
                    'Give the interface its two regions.')
            zone = self._zone_interface(intent, relation)
            return self._lower_conformal(
                group, geometry, refinement, label, row, relation,
                zone_volume=None if zone is None else zone.zone_volume)
        if role == model.NON_CONFORMAL:
            relation = self._valid_relation(intent, key, model.NON_CONFORMAL)
            if relation is None:
                raise SurfaceRoleRefusal(
                    label, 'a non-conformal region interface needs its '
                    'relation', 'Give the interface its two sides and '
                    'regions.')
            if self._zone_interface(intent, relation) is not None:
                # DP-6678. A sliding interface around a cell zone inside
                # one region: internal faces around the zone, as OpenFOAM
                # 13's propeller tutorial cuts them. The export splits them
                # into the pair and couples it nonConformalCyclic.
                return self._lower_conformal(
                    group, geometry, refinement, label, row, relation,
                    zone_volume=self._zone_interface(
                        intent, relation).zone_volume)
            # DP-5761/DP-5762. The owner side is cut as a baffle, so after
            # the region split each region holds one side as a boundary
            # patch; the export couples the two with
            # createNonConformalCouples, owner and neighbour each named with
            # their region.
            entry = {'faceZone': name, 'faceType': 'baffle',
                     'patchInfo': {'type': 'patch'}}
            entry.update(self._interface_region_zone(relation))
            return entry
        raise SurfaceRoleRefusal(
            label, f'its role "{role}" is not one snappyHexMesh can build',
            'Choose another role.')

    def _internal_face_cell_zone(self, role, group, geometry, refinement,
                                 row) -> dict:
        """The cell zone of an imported body whose surfaces are internal faces.

        DP-8034. Geometry > Rotating or porous zone types an imported body
        Cell zone and makes its surfaces internal faces. They were written as
        a face zone alone, and snappyHexMesh made no ``cellZones`` at all
        (measured: a porous body in a duct), so a rotating or porous set-up
        had no cells to act on. The cells are named from a point inside the
        body, as for a sliding zone: the one recorded for it, or one measured
        inside its closed surfaces. Without either nothing is written, and
        :meth:`_say_bodies_without_their_zone` says so.
        """
        from foammesh.db import surface_intent as model

        key = model._text(row.get('volume'))
        volume = self._collection_item('geometry', key) if key else None
        if (volume is None or self._item_value(volume, 'gType') != 'volume'
                or str(self._enum_value(self._item_value(
                    volume, 'cfdType')) or '') != 'cellZone'):
            return {}
        if role == model.JUMP and sum(
                str(self._item_value(other, 'volume')) == key
                for other in self._elements('geometry').values()
                if self._item_value(other, 'gType') == 'surface') > 1:
            # One side of the body is a fan or a porous sheet, whose face
            # zone keeps its own name; the other sides carve the zone.
            return {}
        zone = self._zone_name(volume)
        if str(self._enum_value(self._item_value(
                refinement, 'zoneMode', 'inside')) or 'inside') != 'inside':
            return {'cellZone': zone,
                    **self._zone_selection(refinement, group)}
        seed = self._interface_seed(geometry, refinement, volume=volume)
        if seed is None:
            points = self.__dict__.setdefault('_body_points', {})
            held = (key, tuple(str(item['file']) for item in self.surfaces))
            if held not in points:
                points[held] = self._body_inside_point(key)
            if points[held] is None:
                self.__dict__.setdefault('_unzoned_bodies', {})[zone] = str(
                    self._item_value(volume, 'name', zone))
                return {}
            seed = {'mode': 'insidePoint', 'insidePoint': points[held]}
        return {'cellZone': zone, **seed}

    def _say_bodies_without_their_zone(self, surfaces) -> None:
        """DP-8034. Name each body typed Cell zone that no surface zones."""
        made = {entry.get('cellZone') for entry in surfaces.values()}
        for zone, name in self.__dict__.pop('_unzoned_bodies', {}).items():
            if zone not in made:
                self.warn(
                    'zone.body_not_closed',
                    f'{name} is a cell zone, but its surfaces do not close '
                    f'around it, so no point inside it is known and the mesh '
                    f'gets no cell zone {zone}. Close the body, or give the '
                    f'surface refinement of one of its surfaces the zone '
                    f'selection "insidePoint" and a point inside {name}.',
                    field_id='geometry', requested='cellZone', applied=None)

    def _interfaces_without_free_standing_faces(self, castellated) -> None:
        """No free-standing zone faces where a region interface is cut.

        DP-6682. MEASURED on the FoamCAD rotor (walk t8): with the interface
        zoned from the tank's point, snappyHexMesh still kept 48 "free-standing"
        face-zone faces, cut by the surface but with tank cells on both sides
        (at the cylinder's edges). Each became a baffle pair inside the tank,
        so after the split the neighbour side's patch held faces in both
        regions and the export refused the interface. An interface between
        two regions has no faces inside one region, which is what
        ``allowFreeStandingZoneFaces false`` tells snappy.

        The switch is case-wide, and a sheet with no cell zone (an internal
        face or a blocking baffle) needs it on. So it is turned off only
        when every face zone written bounds a cell zone and at least one is
        a region interface. When the person's setting was on, the change is
        recorded with both values.
        """
        surfaces = castellated.get('refinementSurfaces') or {}
        zoned = [entry for entry in surfaces.values()
                 if isinstance(entry, dict) and 'faceZone' in entry]
        if not zoned or not all('cellZone' in entry for entry in zoned):
            return
        # DP-6678. The interface of a cell-zone body inside a region is the
        # same: its faces all lie between the zone and the cells around it.
        if not (any(entry.get('faceType') == 'baffle' for entry in zoned)
                or getattr(self, '_zone_interface_lowered', False)):
            return
        requested = castellated.get('allowFreeStandingZoneFaces')
        castellated['allowFreeStandingZoneFaces'] = False
        if str(requested).strip().lower() not in ('false', '0', 'no', 'off'):
            self.warn(
                'snappy.interface_free_standing_faces_off',
                'Free-standing zone faces are switched off for this mesh: '
                'every face zone bounds a cell zone and one of them is a '
                'region interface, whose faces must all lie between its two '
                'regions. Left on, snappyHexMesh keeps faces it cut inside '
                'one region, and the export cannot couple the interface.',
                field_id='castellation/allowFreeStandingZoneFaces',
                requested=True, applied=False)

    def _interface_region_zone(self, relation) -> dict:
        """The cell zone that orients a non-conformal interface's faces.

        DP-6682. MEASURED on the FoamCAD rotor (a closed cylinder around a
        rotating region, walk t7): with ``faceZone`` alone, snappyHexMesh
        orients the interface faces as "free-standing" zone faces. It splits
        them into pieces wherever the hex mesh meets the cylinder's sharp
        edges, 33 of them here, and turns each piece by a vote of the nearby
        surface normals. Pieces of one or two faces went the wrong way, so
        after the region split the owner side's patch held faces in both
        regions and the export refused the interface ("does not hold its two
        sides once each"). A flat interface lined up with the grid hid this.

        Faces on the edge of a cell zone are instead oriented out of that zone
        (``meshRefinementBaffles.C``, "faces on the outside of a cellZone"),
        every one of them. So the first side named by a mesh region with a
        material point is zoned from that point (``mode insidePoint``), under
        the region's name. The export completes the other regions around it
        (``region_zones.complete_region_zones``). A side with no such region
        writes nothing here, as before.
        """
        from foammesh.db import surface_intent as model

        regions = list(self._elements('region').values())
        names = [str(region.value('name') or '') for region in regions]
        for side in ('ownerRegion', 'neighbourRegion'):
            name = model.region_name(relation.get(side))
            if not name or name not in names:
                continue
            # The point snappy is seeded with, moved off a face as it is.
            seeds = self._seeds_off_faces(self._fluid_seeds())
            index = names.index(name)
            if index >= len(seeds):
                continue
            return {'cellZone': name, 'mode': 'insidePoint',
                    'insidePoint': [float(value) for value in seeds[index]]}
        return {}

    def _lower_conformal(self, group, geometry, refinement, label, row,
                         relation, *, zone_volume=None) -> dict:
        """One shared surface carving the cell zone of the region it bounds.

        DP-387 (a closed surface around a zone: ``mode inside``) and DP-421
        (the open interface Split interfaces writes: ``mode insidePoint``
        with the body's seed, ``faceType`` left internal and no
        ``patchInfo``) are the two shapes; both are internal faces, which is
        what makes the mesh conformal across them, and ``splitMeshRegions``
        turns them into the coupled mappedWall pair.
        """
        from foammesh.db import surface_intent as model

        name = group['solver_name']
        # DP-6678: *zone_volume* names the body whose cells are zoned, where
        # the caller knows it (a cell-zone body inside a region).
        volume_key = zone_volume
        if zone_volume is not None:
            self._zone_interface_lowered = True
        for side in ('ownerRegion', 'neighbourRegion'):
            if volume_key is not None:
                break
            volume_key = model.region_key(model._text(relation.get(side)))
        if volume_key is None and model.region_name(
                relation.get('ownerRegion')) is not None:
            # DP-6062. Sides named by the mesh's own regions (seeded on
            # snappy) name no body; the zone carved is the body the
            # interface row hangs off, which Split interfaces records as
            # the one it encloses.
            volume_key = model._text(row.get('volume')) or None
        volume = (None if volume_key is None
                  else self._collection_item('geometry', volume_key))
        kind = None if volume is None else self._item_value(volume, 'gType')
        if kind == 'surface' and str(self._enum_value(self._item_value(
                volume, 'cfdType')) or '') == 'cellZone':
            # A closed surface typed cell zone itself: the zone it encloses
            # takes the surface's name, as it always did.
            zone = name
        elif kind == 'volume':
            zone = self._zone_name(volume)
        else:
            raise SurfaceRoleRefusal(
                label, 'neither region of its conformal relation is a body '
                'whose cells the surface can zone',
                'Record the body on one side of the interface as its region.')
        mode = str(self._enum_value(self._item_value(
            refinement, 'zoneMode', 'inside')) or 'inside')
        # Which of the two shapes the surface is: an open interface (the
        # Split interfaces row, or one authored as an interface) is seeded
        # by a point inside the body; a closed zone boundary encloses it.
        legacy = model._text(row.get('cfdType'))
        carving = (legacy == 'interface'
                   or model._text(row.get('intentOrigin'))
                   in model.STATED_ORIGINS)
        seed = None
        if mode == 'inside' and carving:
            seed = self._interface_seed(geometry, refinement, volume=volume)
            if seed is None and zone_volume is not None:
                # DP-6738. A body whose own surfaces close around it says
                # itself where its inside is.
                point = self._body_inside_point(zone_volume)
                if point is not None:
                    seed = {'mode': 'insidePoint', 'insidePoint': point}
        if seed is not None:
            return {'faceZone': name, 'cellZone': zone, **seed}
        if legacy == 'interface' and mode == 'inside':
            raise SurfaceRoleRefusal(
                label, 'it is an open interface carving the cell zone of '
                f'{zone}, and no point inside that body is recorded',
                f'On the Refinement page set Cell zone side of the group of '
                f'{label} to Inside point and give a point in {zone}, then '
                'mesh again.',
                on_refinement=True)
        entry = {'cellZone': zone, 'faceZone': name, 'faceType': 'internal'}
        entry.update(self._zone_selection(refinement, group))
        return entry

    def _external_patch_type(self, label, *, category, patch_type,
                             inferred) -> str:
        """The mesh type of an external boundary, or a refusal.

        DP-5764: the symmetry purpose is OpenFOAM ``symmetry``; a snapped
        surface is never exactly planar and ``symmetryPlane`` refuses it (SR0
        probe 5). DP-5786: ``empty`` and ``wedge`` describe a one-cell-thick
        mesh snappyHexMesh never builds; they were replaced by ``wall`` with a
        warning, which solved a different problem quietly. They are refused.
        """
        from .surface_roles import type_for_category

        if inferred or not patch_type:
            patch_type = type_for_category(category)
        if patch_type in self._MESH_CONSTRAINED_PATCH_TYPES:
            how = 'its purpose was read from its name, and ' if inferred else ''
            article = 'an' if patch_type[0] in 'aeiou' else 'a'
            raise SurfaceRoleRefusal(
                label, f'{how}{article} {patch_type} patch needs a mesh one cell '
                'thick (a 2-D slab or an axisymmetric wedge), and '
                'snappyHexMesh builds a three-dimensional mesh',
                'Mesh a 2-D or axisymmetric case on the Gmsh route, or give '
                'the surface another purpose' + (
                    ' (or rename it so its name does not start with '
                    f'"{patch_type}")' if inferred else '') + '.')
        if patch_type == 'symmetryPlane':
            raise SurfaceRoleRefusal(
                label, 'snappyHexMesh snaps the surface, so its faces are '
                'never exactly planar and OpenFOAM refuses them as a '
                'symmetryPlane',
                'Use the symmetry type.')
        if patch_type not in ('patch', 'wall', 'symmetry'):
            raise SurfaceRoleRefusal(
                label, f'"{patch_type}" is not a type an external boundary '
                'can be given on snappyHexMesh',
                'Use patch, wall or symmetry; a coupled type comes from a '
                'periodic relation.')
        return patch_type

    def _regions_entry(self, surface, group_entries) -> dict:
        """One staged surface holding several regions.

        DP-5850. Zone keys are read per surface only, so a ``faceZone`` (or a
        ``cellZone``, a ``faceType``, a ``mode``) written inside a ``regions``
        entry was dropped by OpenFOAM without a word -- an internal face, a
        baffle or a zone boundary that shares its file with other surfaces
        became a plain patch. When every region of the surface carries the
        same zone keys they are lifted to the surface, where they are read;
        a surface whose regions want different ones is refused.
        """
        zoned = {region: {key: entry[key] for key in self._SURFACE_ONLY_KEYS
                          if key in entry}
                 for region, entry in group_entries.items()}
        if not any(zoned.values()):
            return {'level': [0, 0], 'regions': group_entries}
        shapes = {json.dumps({key: value for key, value in keys.items()
                              if key != 'faceZone'}, sort_keys=True)
                  for keys in zoned.values()}
        faces = {str(keys.get('faceZone')) for keys in zoned.values()}
        lifted = dict(next(iter(zoned.values())))
        if (all(zoned.values()) and len(shapes) == 1
                and (len(faces) == 1 or 'cellZone' in lifted)):
            if len(faces) > 1:
                # One conformal zone boundary in several pieces: one face
                # zone, named after the surface. Around a cell zone it has
                # the name the export makes that zone's faces under
                # (``zone_split``, DP-6738), so the exported mesh holds them
                # once.
                lifted['faceZone'] = (
                    foam_word(f'{lifted["cellZone"]}_interface')
                    if 'cellZone' in lifted else foam_word(surface['name']))
            regions = {region: {key: value for key, value in entry.items()
                                if key not in self._SURFACE_ONLY_KEYS}
                       for region, entry in group_entries.items()}
            return {'level': [0, 0], **lifted, 'regions': regions}
        named = sorted(region for region, keys in zoned.items() if keys)
        if all(zoned.values()) and len(shapes) == 1:
            # DP-7570. They have the same role already.
            raise SurfaceRoleRefusal(
                ', '.join(named), f'they have one role and share the surface '
                f'file {surface["name"]}, and snappyHexMesh makes one face '
                'zone or baffle of a surface file, so they would become one',
                'Import each from a file of its own, or merge them into one '
                'boundary.')
        raise SurfaceRoleRefusal(
            ', '.join(named), f'it shares the surface file {surface["name"]} '
            'with surfaces of another role, and snappyHexMesh reads face '
            'zones, cell zones and baffles per surface file only, so its '
            'role would be dropped',
            'Split it into a surface of its own (import it as its own file; '
            'the Automatic conformal pairing only moves faces two bodies '
            'share, so it does not separate a non-conformal side), or give '
            'every surface in '
            'the file the same role.')

    #: DP-668. The modelled shapes whose ``<name>_surface`` row a surface
    #: refinement group can refine: each is registered in ``geometry{}`` as a
    #: closed searchable surface (searchableBox, searchableSphere,
    #: searchableCylinder), which OpenFOAM 13 accepts in
    #: ``refinementSurfaces`` exactly as it accepts a triSurface.
    _CLOSED_PRIMITIVE_SHAPES = ('hex', 'sphere', 'cylinder')

    def _bound_closed_primitive_surfaces(self):
        """``(volume_key, volume, surface, group)`` per bound shape surface.

        DP-668. The surface row a box, sphere or cylinder carries, bound to a
        surface refinement group, on a shape the writer registers under its
        volume's name. The bounding Hex6 is the block, never a shape.
        """
        bounding = self._bounding_hex6_key()
        elements = self._elements('geometry')
        for geometry_id, surface in elements.items():
            if self._item_value(surface, 'gType') != 'surface':
                continue
            if self._item_value(surface, 'shape') not in self._CLOSED_PRIMITIVE_SHAPES:
                continue
            group = self._collection_item(
                'castellation/refinementSurfaces',
                self._item_value(surface, 'castellationGroup'))
            if group is None:
                continue
            volume_key = self._item_value(surface, 'volume')
            volume = self._owning_volume(surface)
            if volume is None:
                continue
            if bounding is not None and str(volume_key) == str(bounding):
                continue
            if self._item_value(volume, 'shape') not in self._CLOSED_PRIMITIVE_SHAPES:
                continue
            yield str(volume_key), volume, surface, group

    def _closed_primitive_refinement_surfaces(self) -> dict:
        """``refinementSurfaces`` rows for a box, sphere or cylinder surface.

        DP-668 (supersedes the DP-578 refusal). The picker offers the
        ``<name>_surface`` row a modelled shape carries, and a group bound to
        it promises "refine the cells this shape's surface cuts between these
        two levels". The shape is already a closed searchable surface in
        ``geometry{}`` under the volume's name, so that key takes the group's
        levels here.

        What the faces become: a surface refinement group is a request for
        resolution, so the shape's surface is written as an *internal*
        faceZone named after the surface row -- the mesh conforms to the
        shape and keeps the cells on both sides of it. Written as a plain
        patch instead, snappy would make it a wall and delete everything on
        the far side of it from the location in mesh, carving the shape out
        of the domain; the volume dialog types every shape surface
        ``boundary`` by default, so that would carve every refinement box.
        When the row says ``boundary`` the substitution is said. A row the
        user typed ``interface`` becomes a baffle, as an imported one does.

        DP-7805. A boundary the person stated on the shape's surface is what
        they asked for, so it is written as one; only the boundary a new
        shape starts with is kept internal.
        """
        result: dict[str, dict] = {}
        bound = list(self._bound_closed_primitive_surfaces())
        intent = self._surface_intent() if bound else None
        for _key, volume, surface, group in bound:
            volume_name = str(self._item_value(volume, 'name', f'volume_{_key}'))
            surface_name = str(self._item_value(surface, 'name', f'{volume_name}_surface'))
            group_name = self._item_value(group, 'groupName') or 'a surface group'
            levels = self._item_element(group, 'surfaceRefinement')
            minimum = int(self._item_value(levels, 'minimumLevel', 0))
            maximum = int(self._item_value(levels, 'maximumLevel', minimum))
            if minimum > maximum:
                raise ValueError(
                    f'surface refinement group {group_name}: minimum level '
                    f'{minimum} is above maximum level {maximum}')
            entry: dict[str, object] = {'level': [minimum, maximum]}
            increment = self._item_value(group, 'gapLevelIncrement')
            if increment is not None and str(increment).strip() != '':
                if int(increment) < 0:
                    raise ValueError(
                        f'gap level increment for {surface_name} must not be '
                        f'negative; Foundation 13 rejects a negative '
                        f'levelincrement outright')
                entry['gapLevelIncrement'] = int(increment)
            # Plan 49 SR4. The shape surface's role, not its cfdType: a
            # blocking baffle is a wall pair; an unassessed hand-ticked
            # interface is refused like any other (DP-5760/DP-5784).
            zone = self._primitive_cell_zone(volume, group)
            role = self._primitive_surface_role(
                intent, surface, surface_name, zoned=bool(zone))
            if role == 'regionInterfaceNonConformal':
                self._zone_interface_lowered = True     # DP-6678, DP-7801
            if role == 'blockingBaffle':
                entry.update({'faceZone': shape_word(surface_name),
                              'faceType': 'baffle',
                              'patchInfo': {'type': 'wall'}})
            elif not zone and (wall := self._stated_boundary(
                    intent, surface, surface_name)):
                entry.update(wall)
            else:
                entry.update({'faceZone': shape_word(surface_name),
                              'faceType': 'internal'})
                entry.update(zone)
                if role == 'externalBoundary':
                    self.warn(
                        'refinement.primitive_surface.kept_internal',
                        f'Surface {surface_name} of the modelled '
                        f'{self._item_value(surface, "shape")} {volume_name} '
                        f'is refined at level ({minimum} {maximum}) by group '
                        f'{group_name} and kept as internal faces (faceZone '
                        f'{surface_name}); it is not made a wall, which would '
                        f'cut the shape out of the domain.' + (
                            '' if zone else ' ' + self._HOW_TO_MAKE_A_WALL),
                        field_id='meshing.castellation.surface_refinements',
                        requested='boundary', applied='internal faceZone',
                        severity='info')
            result[shape_word(volume_name)] = entry
        result.update(self._unbound_zone_primitives(
            {key for key, *_rest in bound}))
        return result

    _HOW_TO_MAKE_A_WALL = (
        'If it is a solid body in the flow, set the role of its surface to '
        'External boundary and its purpose to Wall in the surface settings.')

    def _stated_boundary(self, intent, surface, label) -> dict | None:
        """``patchInfo`` of a drawn shape whose surface a person, or the
        model file, said to be an external boundary; ``None`` for the
        boundary every new shape starts as (DP-7805)."""
        from foammesh.db import surface_intent as model

        key = self._intent_key_of(intent, surface)
        if (key is None or intent.role(key) != model.EXTERNAL
                or intent.state(key) == model.UNRESOLVED
                or intent.origin(key) not in model.STATED_ORIGINS
                or str(key) in intent.assessed_here):
            return None
        row = intent.row(key)
        return {'patchInfo': {'type': self._external_patch_type(
            label, category=model._text(row.get('boundaryCategory')) or 'wall',
            patch_type=model._text(row.get('meshPatchType')),
            inferred=False)}}

    def _drawn_walls(self):
        """``(surface row, patch name)`` of every drawn shape written as a
        boundary of the mesh; snappyHexMesh names the patch as the shape."""
        intent = None
        bounding = self._bounding_hex6_key()
        for _key, surface in self._elements('geometry').items():
            if (self._item_value(surface, 'gType') != 'surface'
                    or self._item_value(surface, 'shape')
                    not in self._CLOSED_PRIMITIVE_SHAPES):
                continue
            volume = self._owning_volume(surface)
            volume_key = str(self._item_value(surface, 'volume'))
            if (volume is None or self._primitive_cell_zone(volume)
                    or self._item_value(volume, 'shape')
                    not in self._CLOSED_PRIMITIVE_SHAPES
                    or bounding is not None and volume_key == str(bounding)):
                continue
            intent = intent or self._surface_intent()
            if self._stated_boundary(intent, surface, str(
                    self._item_value(surface, 'name', ''))):
                yield surface, shape_word(str(self._item_value(
                    volume, 'name', f'volume_{volume_key}')))

    def drawn_boundaries(self) -> tuple[tuple[str, str], ...]:
        """``(patch, category)`` of the :meth:`_drawn_walls` (DP-8393)."""
        return tuple(
            (patch, str(self._item_value(surface, 'boundaryCategory', '')
                        or 'wall'))
            for surface, patch in self._drawn_walls())

    def drawn_patches(self) -> dict[str, str]:
        """``{key of the shape: patch}`` of the :meth:`_drawn_walls`."""
        return {str(self._item_value(surface, 'volume')): patch
                for surface, patch in self._drawn_walls()}

    def _primitive_cell_zone(self, volume, group=None) -> dict:
        """``cellZone`` and its ``mode`` for a shape that is a cell zone.

        DP-7038. Geometry > Rotating or porous zone types the new box,
        sphere or cylinder ``cfdType cellZone`` and its surface an internal
        face, but the surface was written as a ``faceZone`` alone: snappy
        made the face zone and no cell zone, so an MRF, sliding or porous
        set-up had no cells to act on. A closed searchable shape knows its
        own inside, so ``mode inside`` selects the zone's cells -- unless
        the refinement *group* of its surface asks for another side
        (DP-7573: that choice was offered and not read).
        """
        cfd_type = str(self._enum_value(
            self._item_value(volume, 'cfdType', 'none')) or 'none')
        if cfd_type != 'cellZone':
            return {}
        zone = self._zone_name(volume)
        if group is None:
            return {'cellZone': zone, 'mode': 'inside'}
        return {'cellZone': zone,
                **self._zone_selection(group, {'solver_name': zone})}

    def _unbound_zone_primitives(self, bound_keys) -> dict:
        """Cell zones, and shapes given a role, that no group refines.

        DP-7038. A zone made on the sheet binds no surface group, and only
        a bound surface reached ``refinementSurfaces``, so such a zone wrote
        neither its face zone nor its cell zone. Its surface is written at
        level (0 0), adding no refinement, with the zone keys.
        """
        result: dict[str, dict] = {}
        bounding = self._bounding_hex6_key()
        elements = self._elements('geometry')
        intent = None
        for geometry_id, surface in elements.items():
            if self._item_value(surface, 'gType') != 'surface':
                continue
            if self._item_value(surface, 'shape') not in self._CLOSED_PRIMITIVE_SHAPES:
                continue
            volume_key = self._item_value(surface, 'volume')
            if volume_key is None or str(volume_key) in bound_keys:
                continue
            if bounding is not None and str(volume_key) == str(bounding):
                continue
            volume = self._owning_volume(surface)
            if (volume is None or self._item_value(volume, 'shape')
                    not in self._CLOSED_PRIMITIVE_SHAPES):
                continue
            zone = self._primitive_cell_zone(volume)
            volume_name = str(self._item_value(
                volume, 'name', f'volume_{volume_key}'))
            surface_name = str(self._item_value(
                surface, 'name', f'{volume_name}_surface'))
            if intent is None:
                intent = self._surface_intent()
            # An MRF or porous zone's surface is an internal face.
            # DP-7801. A sliding zone's is a non-conformal interface around
            # its cell zone: cut as the same internal faces, which the export
            # splits into the pair, as ``_lower_role`` does for a body.
            # DP-7563. A jump surface or a baffle stated on a shape is its
            # surface's own too, whether the shape is a cell zone or not.
            role = self._intent_role_of(intent, surface)
            # DP-7569. Typed a cell zone in the shape dialog, its surface is
            # still a boundary row, which reads as a conformal interface: the
            # zone was skipped without a word.
            if role == 'externalBoundary':
                wall = self._stated_boundary(intent, surface, surface_name)
                if wall and not zone:           # DP-7805
                    result[shape_word(volume_name)] = {'level': [0, 0], **wall}
                    continue
                if not self._said_of_a_boundary_not_made(
                        volume, volume_name, surface_name, zone):
                    continue
            elif (role not in self._SHAPE_FACE_ROLES
                    and not (zone and role in self._ZONE_INTERFACE_ROLES)):
                continue
            if zone and role == 'regionInterfaceNonConformal':
                self._zone_interface_lowered = True     # DP-6678
            entry = {'level': [0, 0], 'faceZone': shape_word(surface_name),
                     'faceType': 'internal'}
            if role == 'blockingBaffle':
                entry.update({'faceType': 'baffle',
                              'patchInfo': {'type': 'wall'}})
            result[shape_word(volume_name)] = {**entry, **zone}
        return result

    def _said_of_a_boundary_not_made(self, volume, name, surface_name,
                                     zone) -> bool:
        """Warn that a drawn shape's surface is no wall of the mesh; whether
        it is written all the same, for the *zone* it surrounds (DP-7805)."""
        shape = {'hex': 'box'}.get(
            str(self._item_value(volume, 'shape')),
            str(self._item_value(volume, 'shape')))
        if zone:
            self.warn(
                'geometry.shape.boundary_not_written',
                f'{surface_name} surrounds the cell zone {name}, so it is '
                f'written as faces inside the mesh, not as a boundary: cells '
                f'go on through it.', field_id='geometry',
                requested='boundary', applied='internal faceZone',
                severity='warning')
            return True
        if self._item_value(volume, 'castellationGroup') is None:
            self.warn(
                'geometry.shape.boundary_not_written',
                f'The drawn {shape} {name} has no effect on this mesh: it is '
                f'neither a wall nor a zone nor a refinement, and the flow '
                f'goes through it. {self._HOW_TO_MAKE_A_WALL} Otherwise give '
                f'it a cell zone or a refinement group, or delete it.',
                field_id='geometry', requested='boundary', applied=None,
                severity='warning')
        return False

    #: The roles of a drawn cell zone's surface towards the cells around it.
    _ZONE_INTERFACE_ROLES = (
        'regionInterfaceConformal', 'regionInterfaceNonConformal')

    def _intent_role_of(self, intent, surface):
        """The role of a modelled shape's surface row, or ``None``; never refuses."""
        from foammesh.db import surface_intent as model

        key = self._intent_key_of(intent, surface)
        if key is None or intent.state(key) == model.UNRESOLVED:
            return None
        return intent.role(key)

    def _intent_key_of(self, intent, surface):
        """The key of a modelled shape's surface row, or ``None``."""
        from foammesh.db import surface_intent as model

        for candidate, row in intent.geometry.items():
            if (model._is_surface(row) and str(row.get('name')) ==
                    str(self._item_value(surface, 'name'))
                    and model._text(row.get('shape')) ==
                    str(self._item_value(surface, 'shape'))):
                return candidate
        return None

    def _primitive_surface_role(self, intent, surface, label, *,
                                zoned=False) -> str:
        """The SR1 role of a modelled shape's surface row, or a refusal.

        DP-7801. The surface of a cell zone (*zoned*) may be a sliding
        interface: its faces are cut inside the mesh and the export splits
        them into the pair.
        """
        from foammesh.db import surface_intent as model

        key = None
        for candidate, row in intent.geometry.items():
            if (model._is_surface(row) and str(row.get('name')) ==
                    str(self._item_value(surface, 'name'))
                    and model._text(row.get('shape')) ==
                    str(self._item_value(surface, 'shape'))):
                key = candidate
                break
        if key is None:
            return model.EXTERNAL
        role = intent.role(key)
        if role is None or intent.state(key) == model.UNRESOLVED:
            raise SurfaceRoleRefusal(
                label, intent.issue(key) or 'it has no role',
                'Choose its role in the surface settings, then mesh again.')
        if role == model.NON_CONFORMAL and not zoned:
            raise SurfaceRoleRefusal(
                label, 'the surface of a modelled box, sphere or cylinder '
                'that is no cell zone cannot be one side of a non-conformal '
                'interface',
                'Give the shape the type Cell zone, or model the contact as '
                'an imported surface.')
        return role

    def _warn_primitive_surface_bindings(self) -> None:
        """Say so when a surface group is bound to a modelled shape's surface.

        DP-578 (field audit 0924 snappy-front D5). Only imported surfaces
        reach ``refinementSurfaces`` through a surface group. The surface row
        the volume dialog makes for a box, sphere or cylinder (or a plane,
        disk, plate or Hex6 face) has no writer, so a group bound to one wrote
        nothing and nothing said so. Entry now refuses the binding; a project
        saved before that is reported here.
        """
        written = {
            str(self._item_value(surface, 'name'))
            for _key, _volume, surface, _group
            in self._bound_closed_primitive_surfaces()}
        for geometry_id, geometry in self._elements('geometry').items():
            if self._item_value(geometry, 'gType') != 'surface':
                continue
            shape = self._item_value(geometry, 'shape')
            if shape in ('triSurfaceMesh', '', None):
                continue
            if str(self._item_value(geometry, 'name')) in written:
                continue  # DP-668: a box, sphere or cylinder surface is written
            group = self._collection_item(
                'castellation/refinementSurfaces',
                self._item_value(geometry, 'castellationGroup'))
            if group is None:
                continue
            name = self._item_value(geometry, 'name', f'surface_{geometry_id}')
            self.warn(
                'refinement.primitive_surface.unwritten',
                f'Surface {name} is the {shape} surface of a modelled shape; '
                f'surface refinement group '
                f'{self._item_value(group, "groupName", "")} refines imported '
                f'surfaces and the surface of a box, sphere or cylinder only, '
                f'so nothing was written for it. Refine the '
                f'shape through a volume refinement group instead.',
                field_id='meshing.castellation.surface_refinements',
                requested=name, applied='not written')

    # -- C31-11: the three per-surface settings v13 reads and we did not --- #

    def _add_perpendicular_angle(self, entry, refinement, group) -> None:
        """Write ``perpendicularAngle``, in radians, when the row asks for one.

        DP-21. The user is asked for degrees -- the field metadata carries
        ``'unit': 'deg'``, the schema range is a half-turn, and the message
        below says so -- but Foundation 13 reads this one key raw.
        ``refinementSurfaces.C:141`` takes it with a plain ``readIfPresent``
        and nothing on the path to ``meshRefinementProblemCells.C:252-256``
        applies ``degToRad``; the comparison there is
        ``mag(n & nearestNormal) < Foam::sin(angle)``. Every other angle v13
        reads -- ``resolveFeatureAngle``, ``planarAngle``, ``featureAngle``,
        ``slipFeatureAngle``, ``minMedialAxisAngle``, ``includedAngle`` --
        goes through ``lookup<scalar>(..., unitDegrees)``. This one does not,
        so the conversion has to happen here.

        Written unconverted, the documented value ``10`` is silently inert:
        ``sin(10 rad)`` is -0.544 and no magnitude is below a negative
        number. Converted, ``10`` is ``sin(10 deg) = 0.174`` -- a shallow
        threshold that removes cells, which is what the label promises.

        The range stays 0..180 for the reason recorded in the schema: the
        control saturates at 90 degrees (``sin`` = 1, every face admitted)
        and 90..180 mirrors 0..90, so nothing in the shipped range is
        undefined and no stored project has to be rewritten.
        """
        angle = self._item_value(refinement, 'perpendicularAngle')
        if angle is None or str(angle).strip() == '':
            return
        angle = float(angle)
        if not 0.0 <= angle <= 180.0:
            raise ValueError(
                f'perpendicular angle for {group["solver_name"]} must be '
                f'between 0 and 180 degrees; it is compared against the angle '
                f'between the surface normal and the base-grid direction')
        entry['perpendicularAngle'] = math.radians(angle)

    def _add_patch_groups(self, entry, refinement, group) -> None:
        """Write ``patchInfo/inGroups`` when the row names any groups.

        The names are whitespace- or comma-separated because a patch group is
        a ``word``: it may not contain either, so both are unambiguous
        separators and a user typing one list or the other gets the same
        result.
        """
        names = self._patch_group_names(refinement)
        if not names:
            return
        patch_info = entry.get('patchInfo')
        if not isinstance(patch_info, dict):
            # A faceZone-only entry creates no patch, so there is nothing for
            # a patch group to name. Saying so beats writing a key into a
            # dictionary snappy will never look at.
            self.warn(
                'refinement.surface.in_groups_unused',
                f'{group["solver_name"]} names the '
                f'{agreeing(len(names), "patch group")} '
                f'{" ".join(names)}, but it is written as an internal face '
                f'zone rather than a patch, so snappyHexMesh creates no patch '
                f'for the group to hold',
                field_id='castellation/refinementSurfaces',
                requested=' '.join(names), applied='(no patch created)',
                severity='warning')
            return
        patch_info['inGroups'] = list(names)

    def _patch_group_names(self, refinement) -> tuple:
        raw = self._item_value(refinement, 'patchGroups', '')
        text = str(raw or '').replace(',', ' ')
        names = tuple(dict.fromkeys(part for part in text.split() if part))
        for name in names:
            if not name.replace('_', '').replace('.', '').isalnum():
                raise ValueError(
                    f'{name!r} is not a valid OpenFOAM patch group name; a '
                    f'group name is a word, so it may not contain spaces or '
                    f'punctuation other than _ and .')
        return names

    #: ``surfaceZonesInfo.C:34-40`` -- the four names v13 registers, and the
    #: only four this writer may emit.
    _ZONE_MODES = ('inside', 'outside', 'insidePoint', 'none')

    def _interface_seed(self, geometry, refinement, *, volume=None):
        """``mode insidePoint`` and the seed, for an interface that carves.

        DP-421. ``mode inside`` means "the volume this surface encloses", and
        an interface encloses nothing -- it is a patch between two bodies, and
        it is open. ``surfaceZonesInfo.C:79-82`` makes the point mandatory
        under ``insidePoint``, so the mode is not a choice here and the seed
        has to come from somewhere: the volume the interface bounds records
        one when the geometry split that produced this surface found it, and
        the refinement group ``zoneInsidePoint`` answers for a user who placed
        it by hand.

        ``None`` when neither said anything, and that answer is the whole
        reason this returns rather than raises. An ``interface`` on a zoned
        volume with no seed anywhere is an older project, or a hand-typed
        baffle inside a porous region, and DP-387 pinned what it has always
        produced: ``faceType baffle`` and a patch. Carving is the new reading
        and it needs a fact the old shape does not carry, so the absence of
        that fact is what tells the two apart. Nothing that meshes today
        changes; only a project that records a seed gets the v13 shape.
        """
        if volume is None:
            volume = self._owning_volume(geometry)
        point = None
        if volume is not None and bool(
                self._item_value(volume, 'zoneInsidePointSet', False)):
            point = self._item_element(volume, 'zoneInsidePoint')
        if point is None:
            hand = self._item_element(refinement, 'zoneInsidePoint')
            if hand is not None and any(
                    float(self._item_value(hand, axis, 0.0))
                    for axis in ('x', 'y', 'z')):
                point = hand
        if point is None:
            return None
        coordinates = [float(self._item_value(point, axis, 0.0))
                       for axis in ('x', 'y', 'z')]
        if not all(math.isfinite(value) for value in coordinates):
            raise ValueError(
                f'the inside point for the interface '
                f'{self._item_value(geometry, "name", "")!r} is not a finite '
                f'coordinate, so OpenFOAM 13 cannot say which side of it the '
                f'cell zone lies on')
        return {'mode': 'insidePoint', 'insidePoint': coordinates}

    def _body_inside_point(self, volume_key) -> list[float] | None:
        """A point inside the body row *volume_key*, read off the triangles
        of its own surfaces as they are staged, or ``None``.

        DP-6738. A cylinder imported beside a box and typed *Cell zone* has
        no point recorded: neither editor asks for one, and the surface says
        it already. Nothing is guessed: the point is checked to lie inside
        the closed surface (``interface_split.interior_point``), and a body
        whose surfaces leave a gap gets none, so the run still asks for it.
        """
        from foammesh.core.geometry.interface_split import interior_point

        found = self._body_triangles(volume_key)
        if found is None:
            return None
        triangles, coordinates = found
        known = self.__dict__.setdefault('_points_read', {})
        if id(found) not in known:
            known[id(found)] = interior_point(triangles, coordinates)
        point = known[id(found)]
        if point is None:
            return None
        point = [float(value) for value in self._away_from_the_walls(
            point, triangles, coordinates)]
        self.__dict__.setdefault('_measured_points', set()).add(tuple(point))
        return point

    def _body_triangles(self, volume_key) -> tuple[list, list] | None:
        """``(triangles, coordinates)`` of the closed surface of the body row
        *volume_key*, or ``None`` when its surfaces do not close."""
        from foammesh.core.geometry import zone_faces

        rows = {str(key) for key, row in self._elements('geometry').items()
                if self._item_value(row, 'gType') == 'surface'
                and str(self._item_value(row, 'volume')) == str(volume_key)}
        # DP-8960. And the surfaces it shares that are a row of another body.
        rows.update(zone_faces.interfaces_of(
            self._surface_intent().document, volume_key))
        if not rows:
            return None
        keys = self._group_geometry_binding_keys()
        pieces = []
        for surface in self.surfaces:
            groups = self._surface_groups(surface)
            own = [group for group in groups
                   if keys.get(group['solver_name']) in rows]
            if not own:
                continue
            path = self._surface_file(surface)
            if path is None:
                return None
            names = {str(name) for group in own for name in (
                group.get('source_regions') or (group['source_region'],))}
            stat = path.stat()
            pieces.append((
                str(path), stat.st_mtime_ns, stat.st_size,
                tuple(sorted(names)) if len(own) < len(groups) or (
                    surface.get('piece') and path.name != surface['file'])
                else None))
        # Read once for each builder: a duct may have a million triangles.
        read = self.__dict__.setdefault('_triangles_read', {})
        if tuple(pieces) not in read:
            read[tuple(pieces)] = self._closed_triangles(pieces)
        return read[tuple(pieces)]

    @staticmethod
    def _closed_triangles(pieces) -> tuple[list, list] | None:
        from foammesh.core.geometry.body_regions import (
            _solid_triangles, _triangles)

        triangles, coordinates = [], []
        for path, _written, _size, names in pieces:
            part = (_triangles([path]) if names is None
                    else _solid_triangles(path, set(names)))
            if part is None:
                return None             # its part of the file is not known
            base = len(coordinates)
            coordinates.extend(part[1])
            triangles.extend(tuple(base + node for node in item)
                             for item in part[0])
        if not triangles or not _closes(triangles, coordinates):
            return None
        return triangles, coordinates

    def _away_from_the_walls(self, point, triangles, coordinates) -> tuple:
        """*point*, or one deeper in its body when a wall is within a cell.

        DP-8034. The middle of a ring or an angle lies outside it, so its
        point is a step in from a face; a cell cut by that face can belong to
        the other side of it, and the zone was then made there or not at all.
        """
        from foammesh.core.geometry.clear_point import clear_point, wall_of

        try:
            wall, distance = wall_of(triangles, coordinates)
            found = clear_point(
                point, [distance], [wall], self._cell_reach(point))
        except Exception:  # noqa: BLE001 - it does lie inside the body
            return tuple(point)
        return found[0] if found else tuple(point)

    def _surface_file(self, surface) -> Path | None:
        """The STL of one surface: as staged in the case, else (a dry pass,
        which stages nothing) as the prepared revision holds it."""
        if Path(str(surface.get('file') or '')).suffix.lower() != '.stl':
            return None
        if self.case_dir:
            path = (Path(self.case_dir) / 'constant' / 'triSurface'
                    / str(surface['file']))
            if path.is_file():
                return path
        prepared = self.prepared_geometry
        if isinstance(prepared, dict):
            root = (prepared.get('reference') or {}).get('root')
            manifest = prepared.get('manifest') or {}
        else:
            root = getattr(getattr(prepared, 'reference', None), 'root', None)
            manifest = getattr(prepared, 'manifest', None) or {}
        for source in manifest.get('sources') or () if root else ():
            if source.get('geometry_id') != surface.get('geometry_id'):
                continue
            path = Path(root) / 'sources' / str(
                source.get('surface_prepared_name')
                or source.get('prepared_name') or '')
            return path if path.is_file() else None
        return None

    def _zone_selection(self, refinement, group) -> dict:
        """``mode`` (and ``insidePoint`` when it needs one) for a cell zone."""
        mode = str(self._enum_value(
            self._item_value(refinement, 'zoneMode', 'inside')) or 'inside')
        if mode not in self._ZONE_MODES:
            raise ValueError(
                f'{mode!r} is not a zone selection method OpenFOAM 13 knows; '
                f'surfaceZonesInfo registers {self._ZONE_MODES}')
        selection: dict = {'mode': mode}
        if mode == 'insidePoint':
            point = self._item_element(refinement, 'zoneInsidePoint')
            coordinates = [float(self._item_value(point, axis, 0.0))
                           for axis in ('x', 'y', 'z')]
            # LY13-D1 (DP-2374). The point starts at (0 0 0); writing that for
            # a seed nobody placed put the zone on the wrong side without a
            # word. A coordinate that was given, or a non-zero one an older
            # project holds, is a point; nothing else is.
            if not (bool(self._item_value(
                    refinement, 'zoneInsidePointSet', False))
                    or any(coordinates)):
                raise ValueError(
                    f'{group["solver_name"]} selects its cell zone by a '
                    f'point and has no point; a cell zone selected by a '
                    f'point needs the point. Give a coordinate inside the '
                    f'region you want')
            if not all(math.isfinite(value) for value in coordinates):
                raise ValueError(
                    f'the inside point for {group["solver_name"]} is not a '
                    f'finite coordinate')
            selection['insidePoint'] = coordinates
        return selection

    #: OpenFOAM patch types whose validity is a property of the *mesh*, not
    #: of the surface that names them. `wedge` needs an opposing pair of
    #: planar faces spanning a small angle about a common axis on a mesh one
    #: cell thick; `empty` needs the same one-cell-thick front and back.
    #: snappyHexMesh castellates and snaps a three-dimensional hex mesh and
    #: cannot produce either, so neither type can ever be honoured here.
    _MESH_CONSTRAINED_PATCH_TYPES = ('wedge', 'empty')

    def _record_layer_patch(self, name, layer, result, relative_modes,
                            frozen) -> None:
        """Place one patch into ``layers {}`` -- or deliberately leave it out.

        F-39. v13 reads three states off this block and the writer could only
        ever express one. ``inherit`` omits the patch, which is what makes it
        slide with its neighbours during layer addition; ``freeze`` mentions
        it with ``nSurfaceLayers 0``, which stops both the sliding and the
        extrusion; ``grow`` writes the count and the thicknesses.
        """
        if self._layer_selects_by_pattern(layer):
            # C31-11. This row names its patches by expression, so the
            # geometry binding that led us here says nothing about which
            # patches it covers. _record_layer_patterns writes it once,
            # under its quoted key; writing it here as well would put the
            # same group in the dictionary twice under two different keys.
            return
        values = self._canonical_layer_values(layer)
        if values is None:                       # inherit: not mentioned
            self._layers_left_out.add(name)
            return
        if not values.get('nSurfaceLayers'):     # freeze: mentioned as zero
            frozen.add(name)
            relative_modes.pop(name, None)
            result[name] = values
            return
        relative_modes[name] = values.pop('relativeSizes')
        self._layer_group_names[name] = str(
            self._item_value(layer, 'groupName', '') or '')
        frozen.discard(name)                     # this key is the last word
        result[name] = values

    @staticmethod
    def baffle_patch_names(refinement_surfaces,
                           face_type='baffle') -> tuple[str, ...]:
        """The two patches of every surface snappy cuts as a baffle.

        ``face_type='internal'`` gives those of every face zone inside the
        mesh, which are patches only while snappyHexMesh works (DP-7802).

        v13 names a baffle's patches after its face zone: ``<zone>`` and
        ``<zone>_slave`` (snappyHexMesh.C, addFaceZones).
        """
        names: list[str] = []
        for entry in (refinement_surfaces or {}).values():
            if not isinstance(entry, dict):
                continue
            # OpenFOAM's own default is an internal face zone.
            if ((entry.get('faceType') or 'internal') != face_type
                    or not entry.get('faceZone')):
                continue
            zone = str(entry['faceZone'])
            for name in (zone, f'{zone}_slave'):
                if name not in names:
                    names.append(name)
        return tuple(names)

    def _with_baffle_layer_entries(self, layer_surfaces, refinement_surfaces):
        """Keep the layer stage from merging faces on a baffle's patches.

        DP-6068. MEASURED on the sr9-snappy-baffle case (OpenFOAM 13, 15
        processors): a blocking baffle ``plate`` with no layers asked for
        anywhere still killed the layers stage with ``combineFaces``
        "Multiple outside loops". addLayers merges coplanar faces on every
        meshed patch before it adds anything (``mergePatchFacesUndo``), and
        on a decomposed baffle -- two patches sharing every point, cut by
        processor boundaries -- the merged face has more than one outer
        loop. The same case ran serially, and in parallel with ``plate`` and
        ``plate_slave`` given ``mergeFaces false`` it ran with and without 3
        wall layers (45,625 and 66,844 cells). ``mergeFaces`` is read per
        patch only from a patch's own ``layers`` entry, and that entry needs
        ``nSurfaceLayers``, so each baffle patch gets one: the count the
        person asked for (whichever key v13 would apply last), else 0.
        """
        baffles = self.baffle_patch_names(refinement_surfaces)
        if not baffles:
            return layer_surfaces
        walls = self.baffle_patch_names({
            key: entry for key, entry in refinement_surfaces.items()
            if isinstance(entry, dict)
            and (entry.get('patchInfo') or {}).get('type') == 'wall'})
        patterns = dict(getattr(self, '_layer_pattern_patches', {}) or {})
        result = dict(layer_surfaces)
        for name in baffles:
            applied = None
            for key, values in layer_surfaces.items():
                if key == name or name in patterns.get(key, ()):
                    applied = values            # v13: the last key wins
            entry = dict(applied) if applied else {'nSurfaceLayers': 0}
            if int(entry.get('nSurfaceLayers') or 0) > 0 and name in walls:
                # DP-7571. MEASURED on a free, a standing and a spanning
                # plate: "Set displacement to zero for all 289 non-manifold
                # points", and not one of its faces extruded.
                self.warn(
                    'layers.baffle.none_grown',
                    f'{name}: snappyHexMesh adds no layers on a baffle, '
                    f'because its two sides share their points. The '
                    f'{entry["nSurfaceLayers"]} asked for are written, and '
                    f'none will be added. A thin closed body in its place '
                    f'gets layers on both sides.',
                    field_id='addLayers/layers',
                    requested=entry['nSurfaceLayers'], applied=0,
                    severity='warning')
            entry['mergeFaces'] = False
            result.pop(name, None)              # placed last, so it applies
            result[name] = entry
        return result

    def _with_farfield_layer_entry(self, layer_surfaces):
        """Keep the layer stage from cutting the outer domain's edges off.

        DP-7714. MEASURED: an outer domain box 2.2 m long lost 364 of its
        6,510 faces, its twelve edges and its corners, when layers were added
        to the body. The box is one patch, so the two or three faces a cell
        has on an edge or a corner are merged into one bent face, the same
        merging as `_with_baffle_layer_entries` stops. The patch keeps the
        layers a person asked for on it, else gets none.
        """
        try:
            if self._cut_farfield() is None:
                return layer_surfaces
        except ValueError:                  # the launch gate names the reason
            return layer_surfaces
        from foammesh.core.mesh import snappy_farfield

        name = snappy_farfield.PATCH
        applied = None
        for key, values in layer_surfaces.items():
            quoted = str(key).startswith('"')
            if key == name or (
                    quoted and matching_patches(key.strip('"'), (name,))):
                applied = values            # v13: the last key wins
        result = dict(layer_surfaces)
        result.pop(name, None)              # placed last, so it applies
        result[name] = {**(applied or {'nSurfaceLayers': 0}),
                        'mergeFaces': False}
        return result

    @staticmethod
    def _layer_entry_of(layer_surfaces, patterns, name) -> dict | None:
        """What snappyHexMesh reads for the patch *name*: v13 walks the keys
        and the last that names it wins.

        DP-8305. The far side of a face zone (``<zone>_slave``) is no patch a
        person sees, so it is not in *patterns*; a pattern written for the
        zone (``porous.*``) names it to snappyHexMesh all the same.
        """
        applied = None
        for key, values in layer_surfaces.items():
            if (key == name or name in patterns.get(key, ())
                    or key in patterns and matching_patches(
                        str(key).strip('"'), (name,))):
                applied = values
        return applied

    def _with_shared_face_layers_said(self, layer_surfaces,
                                      refinement_surfaces):
        """Say that no layer grows on faces inside the mesh.

        DP-7802. MEASURED on a wall between two regions, 160 faces with 2
        layers asked for: 608 of 768 faces extruded, all but those 160. With
        both sides written the other walls got none either ("Set displacement
        to zero for all 189 non-manifold points"), so only one is.

        DP-8305. MEASURED on a hall with a porous cube and the group
        ``hall|porous.*``, which names both sides: 0 of 2,380 faces extruded,
        and all 1,740 of the hall with the far side written as 0. The same
        with a porous bed from wall to wall and with a rotating body.
        """
        patterns = dict(getattr(self, '_layer_pattern_patches', {}) or {})
        unwritten = getattr(self, '_far_side_not_written', {})
        names = self.baffle_patch_names(refinement_surfaces, 'internal')
        result = dict(layer_surfaces)
        asked = {}
        for name in names:
            entry = self._layer_entry_of(layer_surfaces, patterns, name)
            asked[name] = max(
                0, int((entry or {}).get('nSurfaceLayers') or 0)) \
                or unwritten.get(name, 0)
        for front, back in zip(names[::2], names[1::2]):
            if asked[front] and asked[back]:
                result.pop(back, None)          # placed last, so it applies
                result[back] = {'nSurfaceLayers': 0}
            for name in (front, back):
                if asked[name]:
                    self.warn(
                        'layers.shared_face.none_grown',
                        f'{name}: snappyHexMesh adds no layers on faces '
                        f'between two regions or zones, or on a fan, porous '
                        f'or other face inside the mesh, because both sides '
                        f'share their points. None of the {asked[name]} asked '
                        f'for will be added. Refine that surface to get small '
                        f'cells at it. Between two regions, Gmsh can grow '
                        f'layers on one side.',
                        field_id='addLayers/layers',
                        requested=asked[name], applied=0, severity='warning')
        return result

    #: DP-6678. A sheet is held still while layers are added unless its rim
    #: lies on another surface: comes within this many of its own cells.
    SHEET_ON_A_WALL_CELLS = 0.5

    #: How many points at most are measured along one edge of a rim.
    _RIM_SAMPLES_PER_EDGE = 64

    _free_sheet_cache: dict = {}

    def _largest_background_cell(self) -> float | None:
        """The longest edge of a background cell, or ``None``."""
        try:
            zone = self._fine_zone()
            if zone is not None and zone.method == fine_zone.BANDS:
                return zone.largest(self._banded_axes(zone)[1])
            topology = self.background_topology()
            scale = float(getattr(topology, 'scale', 1) or 1)
            largest = 0.0
            for block in topology.blocks:
                corners = [[float(value) * scale
                            for value in topology.vertices[index][:3]]
                           for index in block.vertices]
                for axis in range(3):
                    span = (max(corner[axis] for corner in corners)
                            - min(corner[axis] for corner in corners))
                    largest = max(largest,
                                  span / max(1, int(block.count(axis))))
        except Exception:  # noqa: BLE001 - no grid: nothing is held
            return None
        return largest if math.isfinite(largest) and largest > 0 else None

    def _staged_polydata(self, surface: dict):
        """One staged STL as polydata (the cache of `_staged_surfaces`)."""
        if not self.case_dir:
            return None
        path = (Path(self.case_dir) / 'constant' / 'triSurface'
                / str(surface.get('file') or ''))
        if path.suffix.lower() != '.stl':
            return None
        try:
            stat = path.stat()
        except OSError:
            return None
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        polydata = CaseBuilder._staged_surface_cache.get(key)
        if polydata is None:
            try:
                from vtkmodules.vtkIOGeometry import vtkSTLReader

                from foammesh.core.geometry.exact_points import (
                    with_exact_points)

                reader = vtkSTLReader()
                reader.SetFileName(str(path))
                reader.Update()
                polydata = with_exact_points(                   # DP-9467
                    reader.GetOutput(), path)
            except Exception:  # noqa: BLE001 - not read: nothing is held
                return None
            CaseBuilder._staged_surface_cache[key] = polydata
        if polydata is None or not polydata.GetNumberOfPoints():
            return None
        return polydata, key

    def _drawn_polydata(self, names) -> dict | None:
        """``{name: (polydata, key)}`` of the drawn shapes *names*, as
        :meth:`_staged_polydata` gives a file; ``None`` if one of them is no
        drawn shape, or has no end."""
        from .shared_wall_names import _surface

        found = {}
        try:
            for key, volume in self._elements('geometry').items():
                name = shape_word(str(self._item_value(
                    volume, 'name', f'volume_{key}')))
                if (name not in names
                        or self._item_value(volume, 'gType') != 'volume'):
                    continue
                shape = self._drawn_shape(volume)
                triangles = self.drawn_shape_triangles(shape)
                if triangles is not None:
                    found[name] = (_surface(triangles),
                                   (name, repr(sorted(shape.items()))))
        except Exception:  # noqa: BLE001 - not read: nothing is held
            return None
        return found if len(found) == len(set(names)) else None

    @classmethod
    def _rim_samples(cls, polydata, spacing: float) -> list:
        """Points along the open rim of *polydata*, no further apart than
        *spacing* (at most `_RIM_SAMPLES_PER_EDGE` to an edge). ``[]`` for a
        closed surface: it has no rim."""
        from vtkmodules.vtkFiltersCore import vtkFeatureEdges

        edges = vtkFeatureEdges()
        edges.SetInputData(polydata)
        edges.BoundaryEdgesOn()
        edges.FeatureEdgesOff()
        edges.NonManifoldEdgesOff()
        edges.ManifoldEdgesOff()
        edges.Update()
        rim = edges.GetOutput()
        samples = []
        for index in range(rim.GetNumberOfCells()):
            cell = rim.GetCell(index)
            if cell.GetNumberOfPoints() != 2:
                continue
            first = rim.GetPoint(cell.GetPointId(0))
            second = rim.GetPoint(cell.GetPointId(1))
            length = math.dist(first, second)
            pieces = 1
            if spacing > 0:
                pieces = max(1, min(cls._RIM_SAMPLES_PER_EDGE,
                                    math.ceil(length / spacing)))
            for step in range(pieces):
                share = step / pieces
                samples.append(tuple(
                    first[axis] + share * (second[axis] - first[axis])
                    for axis in range(3)))
            samples.append(tuple(second))
        return samples

    def free_sheet_patch_names(self, refinement_surfaces) -> tuple[str, ...]:
        """The two patches of every sheet whose rim lies on nothing else.

        DP-6678. A sheet inside a region (an internal face, a jump surface)
        is written ``faceZone`` + ``faceType internal``; while snappyHexMesh
        adds layers the zone is a pair of patches, ``<zone>`` and
        ``<zone>_slave``, and a patch the ``layers`` block does not mention
        slides with the mesh the layers push inwards. MEASURED on the duct
        of ``tests/unit/foamcad_fixture.py`` (OpenFOAM 13, 3 wall layers, a
        0.6 m disc and a 0.6 m square 0.2 m from the walls): after snapping
        the two zones measured 0.2816 and 0.3589 m2 (the surfaces are 0.2816
        and 0.36), after the layers 0.2347 and 0.2894 -- the rims had slid
        0.03 m inwards. With ``nSurfaceLayers 0`` on the four patches they
        stayed at 0.2816 and 0.3589 and the walls kept the same 2.71 layers.

        A sheet whose rim is on a wall is left to slide: held, the layers
        stop short of it (measured on the same duct with the square made to
        span it: 2.69 layers against 2.78). So a sheet with a rim on another
        surface is not named here (`SHEET_ON_A_WALL_CELLS`), and none is when
        that cannot be measured (no case, a surface with no end).

        A rim only near a wall slid as well: held from two background cells
        on, a fan of 0.04 m2 four of its cells from the walls ended at 0.032.
        And one drawn shape in the case let every sheet slide, by a sixth of
        its area: a shape is measured as it is drawn.
        """
        zoned = {}
        for key, entry in (refinement_surfaces or {}).items():
            if (isinstance(entry, dict) and entry.get('faceZone')
                    and entry.get('faceType') == 'internal'
                    and not entry.get('cellZone')):
                zoned[str(key)] = str(entry['faceZone'])
        if not zoned or not self.case_dir:
            return ()
        by_name = {str(surface.get('name')): surface
                   for surface in self.surfaces}
        drawn = [str(key) for key in refinement_surfaces
                 if str(key) not in by_name]
        cell = self._largest_background_cell()
        if cell is None:
            return ()
        needed = {}
        for name in zoned:
            level = refinement_surfaces[name].get('level') or (0,)
            needed[name] = (self.SHEET_ON_A_WALL_CELLS * cell
                            / 2.0 ** int(level[-1]))
        staged = self._drawn_polydata(drawn) if drawn else {}
        if staged is None:
            return ()
        for name, surface in by_name.items():
            read = self._staged_polydata(surface)
            if read is None:
                return ()
            staged[name] = read
        cache_key = (tuple(sorted(key for _data, key in staged.values())),
                     tuple(sorted(zoned.items())),
                     tuple(sorted(needed.items())))
        cached = CaseBuilder._free_sheet_cache.get(cache_key)
        if cached is not None:
            return cached
        names: list[str] = []
        try:
            from foammesh.core.geometry.facets import distance_to

            distances = {}
            for name, zone in sorted(zoned.items()):
                samples = self._rim_samples(staged[name][0], cell)
                if not samples:
                    continue        # closed: it bounds a space of its own
                clear = True
                for other in sorted(staged):
                    if other == name:
                        continue
                    if other not in distances:
                        distances[other] = distance_to(staged[other][0])
                    measure = distances[other].EvaluateFunction
                    if any(abs(float(measure(point))) < needed[name]
                           for point in samples):
                        clear = False
                        break
                if clear:
                    for patch in (zone, f'{zone}_slave'):
                        if patch not in names:
                            names.append(patch)
        except Exception:  # noqa: BLE001 - not measured: nothing is held
            return ()
        CaseBuilder._free_sheet_cache = {cache_key: tuple(names)}
        return tuple(names)

    def _with_free_sheet_layer_entries(self, layer_surfaces,
                                       refinement_surfaces):
        """Hold a free-standing sheet still while the layers are added.

        DP-6678; see :meth:`free_sheet_patch_names`. Only where a layer is
        grown at all, and never over what the person asked of that patch.
        """
        if not any(int((values or {}).get('nSurfaceLayers') or 0) > 0
                   for values in layer_surfaces.values()
                   if isinstance(values, dict)):
            return layer_surfaces
        held = self.free_sheet_patch_names(refinement_surfaces)
        if not held:
            return layer_surfaces
        patterns = dict(getattr(self, '_layer_pattern_patches', {}) or {})
        result = dict(layer_surfaces)
        for name in held:
            if any(key == name or name in patterns.get(key, ())
                   for key in layer_surfaces):
                continue
            result[name] = {'nSurfaceLayers': 0}
        return result

    def _layer_selects_by_pattern(self, layer) -> bool:
        """Whether this layer group names its patches by expression."""
        return str(self._item_value(
            layer, 'patchSelector', 'geometry')) == 'pattern'

    def known_patch_names(self) -> tuple[str, ...]:
        """Every patch name this case is expected to produce.

        Used to say what a pattern currently matches -- in the editor's match
        preview, and here to keep :meth:`frozen_layer_patches` honest about a
        frozen pattern. It is a prediction, not a reading of
        ``constant/polyMesh/boundary``: the mesh does not exist yet when the
        dictionary is written, and a preview that could only speak after the
        run would be no use while the pattern is being typed.
        """
        names: list[str] = []
        for group in self._prepared_groups():
            name = str(group.get('solver_name') or '').strip()
            if name and name not in names:
                names.append(name)
        for patches in self.wall_patches().values():
            names += [name for name in patches if name not in names]
        for label in self._outer_side_names() or [
                label for label, _faces in BOUNDARY_FACES]:
            if label not in names:
                names.append(label)
        if BACKGROUND_PATCH_GROUP not in names:
            names.append(BACKGROUND_PATCH_GROUP)
        return tuple(names)

    def _outer_side_names(self) -> list[str]:
        """DP-9565. The faces of the block, where they are the sides of the
        outer domain and have the names of those."""
        from foammesh.core.mesh import snappy_farfield

        spec = snappy_farfield.active(self.db)
        return (list(snappy_farfield.patch_names_of(spec))
                if spec is not None and spec.sided else [])

    def _pattern_targets(self) -> tuple[str, ...]:
        """Every name a layer pattern can select: the patches, the faces of
        the background block as they are named, and the patch groups."""
        document = self.db.data() if callable(
            getattr(self.db, 'data', None)) else {}
        block = {label for label, _faces in BOUNDARY_FACES}
        names = [name for name in self.known_patch_names()
                 if name not in block]
        try:
            typed = background_mesh.typed_names(document)
        except Exception:  # noqa: BLE001 - a db without the base grid
            typed = []
        if not self._outer_side_names():
            names += (background_mesh.written_names(typed).values()
                      if typed else block)
        for row in self._elements('castellation/refinementSurfaces').values():
            names += str(self._item_value(row, 'patchGroups', '') or ''
                         ).replace(',', ' ').split()
        return tuple(dict.fromkeys(names))

    def layer_pattern_note(self, layer) -> tuple[str, bool]:
        """DP-8522. What to say of the names in the pattern of *layer* that no
        boundary has, and whether the whole pattern selects none; ``('',
        False)`` with nothing to say."""
        pattern = str(self._item_value(layer, 'patchPattern', '') or '')
        if is_no_wall(pattern):
            return '', False
        targets = self._pattern_targets()
        missing = unmatched_alternatives(pattern, targets)
        if not missing:
            return '', False
        nothing = not matching_patches(pattern, targets)
        own = [name for name in targets if name in {
            name for patches in self.wall_patches().values()
            for name in patches} | {str(group.get('solver_name') or '')
                                    for group in self._prepared_groups()}]
        shown = ', '.join(own[:8]) + (
            f' and {len(own) - 8} more' if len(own) > 8 else '')
        name = str(self._item_value(layer, 'groupName', 'layers') or 'layers')
        one = len(missing) == 1
        return (
            f'layer group {name} asks for {names_text(missing)}, and no '
            f'boundary of the case has '
            f'{"that name" if one else "those names"}, so no layers are grown '
            f'{"for it" if nothing else "there"}. '
            + (f'The boundaries of the geometry are {shown}. ' if own else '')
            + CORRECT_THE_PATTERN), nothing

    def layer_pattern_notes(self) -> tuple[str, ...]:
        """The sentences of :meth:`layer_pattern_note` of all layer groups."""
        said = []
        for layer in self._elements('addLayers/layers').values():
            if (not self._layer_selects_by_pattern(layer)
                    or str(self._enum_value(self._item_value(
                        layer, 'layerPolicy')) or '') == 'inherit'):
                continue
            try:
                note, _nothing = self.layer_pattern_note(layer)
            except PatternError:    # refused by name when it is written
                continue
            if note:
                said.append(note[0].upper() + note[1:])
        return tuple(said)

    def take_groups(self, groups) -> None:
        """Name the patches as *groups* do, those of the prepared geometry or
        of the next one: for a page or a command, which stage no files."""
        groups = tuple(groups or ())
        if groups:
            self.surfaces = ({**self.surfaces[0], 'groups': groups},)

    def wall_patches(self) -> dict[str, tuple[str, ...]]:
        """``{surface row key: the patches the mesh gets of it}``.

        DP-8304. The one place that joins a surface with its patches, for all
        who ask which walls a layer group is for: the surface row of a body
        of one surface is ``ball_surface`` and its patch ``ball``, a drawn
        shape's patch has the name of the shape, and a baffle or the cut side
        of a non-conformal interface has a far side, ``<patch>_slave``.
        """
        from foammesh.core.geometry.prepared import patch_names_of_rows

        rows = {str(key): row for key, row in
                self._elements('geometry').items()
                if self._item_value(row, 'gType') == 'surface'}
        found: dict[str, str] = {}
        bound = False
        if self._prepared_groups():
            try:
                found = {key: name for name, key in
                         self._group_geometry_binding_keys().items()}
                bound = True
            except ValueError:      # said when the dictionaries are written
                pass
        if not bound:
            stated = []
            for key, row in rows.items():
                if self._item_value(row, 'shape', 'triSurfaceMesh') not in (
                        None, 'triSurfaceMesh'):
                    continue
                volume = self._owning_volume(row)
                stated.append((
                    key, str(self._item_value(row, 'name', '') or ''),
                    '' if volume is None else str(
                        self._item_value(volume, 'name', '') or ''),
                    str(self._item_value(row, 'patchUuid') or '')))
            found = patch_names_of_rows(stated)
        for surface, patch in self._drawn_walls():
            owner = str(self._item_value(surface, 'volume'))
            found.update({key: patch for key, row in rows.items()
                          if str(self._item_value(row, 'volume')) == owner})
        cut = self._far_sides(rows)
        return {key: (name, f'{name}_slave') if key in cut else (name,)
                for key, name in found.items()}

    def _far_sides(self, rows) -> set:
        """The keys of the surfaces whose far side is a patch of its own."""
        from foammesh.db import surface_intent as model

        roles = {key: str(self._enum_value(self._item_value(
            row, 'surfaceRole')) or '') for key, row in rows.items()}
        cut = {key for key, role in roles.items() if role == 'blockingBaffle'}
        if 'regionInterfaceNonConformal' in roles.values():
            try:
                intent = self._read_surface_intent()
                cut |= {str(relation.get('ownerSurface'))
                        for relation in intent.relations.values()
                        if isinstance(relation, dict)
                        and model._text(relation.get('kind'))
                        == model.NON_CONFORMAL
                        and self._zone_interface(intent, relation) is None}
            except Exception:  # noqa: BLE001 - said by the writer of the pair
                logger.debug('the pairs were not read', exc_info=True)
        return cut

    def _record_layer_patterns(self, result, relative_modes, frozen) -> None:
        """Write one ``"pattern"`` key per layer group that asks for one.

        ``layerParameters.C:265-282`` builds a ``wordRe`` from every key in
        ``layers`` and asks ``boundaryMesh.patchSet`` which patches it names,
        so a quoted key is a regular expression and an unquoted one is a
        literal patch name. When a pattern matches nothing v13 only issues an
        IOWarning and meshes on with no layers there, which is easy to miss in
        a long log -- so this warns at write time, while the user is still
        looking at the case.
        """
        # DP-492. Which patches each quoted key named when it was written, so
        # a request can be reported against the patch names snappy prints.
        self._layer_pattern_patches = {}
        for layer in self._elements('addLayers/layers').values():
            if not self._layer_selects_by_pattern(layer):
                continue
            pattern = str(self._item_value(layer, 'patchPattern', '') or '')
            name = str(self._item_value(layer, 'groupName', 'layers') or 'layers')
            try:
                key = quoted_key(pattern)
                matched = matching_patches(pattern, self.known_patch_names())
            except PatternError as error:
                raise ValueError(
                    f'the layer group {name} matches patches by pattern, but '
                    f'{error}') from error
            if key in result:
                raise ValueError(
                    f'two layer groups both match patches with the pattern '
                    f'{pattern}; OpenFOAM 13 reads one entry per key, so the '
                    f'second would silently replace the first')
            if not matched and is_no_wall(pattern):
                # DP-7411. FoamMesh's own group on a case without a wall:
                # there is nothing to ask the mesher for, and no fault.
                self.warn(
                    'layers.default.no_wall',
                    f'the layer group {name} is on the walls of the case, '
                    f'and the case has no wall now; no layers are grown for '
                    f'it',
                    field_id='addLayers/layers', severity='warning')
                continue
            note, nothing = self.layer_pattern_note(layer)
            if note:
                self.warn(
                    'layers.pattern.matches_nothing' if nothing
                    else 'layers.pattern.name_matches_nothing',
                    note, field_id='addLayers/layers', requested=pattern,
                    applied=', '.join(matched) or '(no patch matched)',
                    severity='warning')
            values = self._canonical_layer_values(layer)
            if values is None:                   # inherit: not mentioned
                self._layers_left_out.update(matched)
                continue
            self._layer_pattern_patches[key] = matched
            if not values.get('nSurfaceLayers'):  # freeze: mentioned as zero
                # Record the names, not the pattern: the achieved-layer report
                # is keyed on the patch names checkMesh reports back.
                frozen.update(matched)
                result[key] = values
                continue
            relative_modes[key] = values.pop('relativeSizes')
            self._layer_group_names[key] = name
            result[key] = values

    def _record_far_side_layers(self, geometry, name, result,
                                relative_modes, frozen) -> None:
        """DP-7571. The layer group of a pair's far side, beside its front's.

        Each side of a baffle or a non-conformal interface is a patch and can
        hold a group of its own; with both set, only the front's was written.
        """
        if self._item_value(geometry, 'layerGroup') is None:
            return
        layer = self._collection_item(
            'addLayers/layers', self._item_value(geometry, 'slaveLayerGroup'))
        if str(self._enum_value(self._item_value(
                geometry, 'surfaceRole')) or '') not in (
                    'blockingBaffle', 'regionInterfaceNonConformal'):
            if layer is not None:               # DP-7802: said, if a face zone
                values = self._canonical_layer_values(layer) or {}
                self._far_side_not_written[f'{name}_slave'] = int(
                    values.get('nSurfaceLayers') or 0)
            return
        if layer is not None:
            self._record_layer_patch(f'{name}_slave', layer, result,
                                     relative_modes, frozen)

    def _say_covered_twice(self, patch: str, layer) -> None:
        """DP-9058. A surface picked by geometry that a pattern of another
        group matches too: one group is used, so say which."""
        mine = str(self._item_value(layer, 'groupName', '') or '')
        for key, matched in self._layer_pattern_patches.items():
            other = self._layer_group_names.get(key, '')
            if patch in matched and other and mine and other != mine:
                self.warn(
                    'layers.group.covered_twice',
                    f'{patch} is covered by the layer groups {other} and '
                    f'{mine}; it gets the layers of {mine}, the group it was '
                    f'picked in',
                    field_id='addLayers/layers', severity='info')
                return

    #: What v13 starts every patch from (``layerParameters.C``): not
    #: mentioned, no layers and free to slide.
    _LAYERS_LEFT_OUT = -1

    def _layer_surfaces(self) -> dict:
        self._layers_left_out: set[str] = set()
        result = self._asked_layer_surfaces()
        # DP-9229. A group that leaves a patch out writes nothing for it, so
        # a pattern of another group ("Walls") still put its layers there.
        # Last, for the last key counts; a surface that is itself on a group
        # that grows keeps that.
        patterns = dict(getattr(self, '_layer_pattern_patches', {}) or {})
        for name in sorted(self._layers_left_out - set(result)):
            if self._layer_entry_of(result, patterns, name) is not None:
                result[name] = {'nSurfaceLayers': self._LAYERS_LEFT_OUT}
        self._frozen_layer_patches -= self._layers_left_out - {
            name for name, entry in result.items()
            if not entry.get('nSurfaceLayers')}
        return result

    def _asked_layer_surfaces(self) -> dict:
        self._far_side_not_written: dict[str, int] = {}
        self._layer_group_names: dict[str, str] = {}
        result: dict[str, dict] = {}
        frozen: set[str] = set()
        if not any(surface.get('groups') for surface in self.surfaces):
            relative_modes: dict[str, bool] = {}
            # DP-7417. v13 walks these keys in order and the last one that
            # names a patch is used (``layerParameters.C:267-292``), so the
            # patterns go first: a surface a person put on a group has that
            # group's layers also where a pattern matches its name.
            self._record_layer_patterns(result, relative_modes, frozen)
            for geometry in self._elements('geometry').values():
                layer_id = self._item_value(geometry, 'layerGroup')
                slave_id = self._item_value(geometry, 'slaveLayerGroup')
                selected_id = layer_id if layer_id is not None else slave_id
                name = str(self._item_value(geometry, 'name', 'patch'))
                self._record_far_side_layers(
                    geometry, name, result, relative_modes, frozen)
                layer = self._collection_item('addLayers/layers', selected_id)
                if layer is None:
                    continue
                if slave_id is not None and layer_id is None:
                    name = f'{name}_slave'
                self._record_layer_patch(
                    name, layer, result, relative_modes, frozen)
                self._say_covered_twice(name, layer)
            # DP-8134. Groups that differ are put into one unit, lengths,
            # by `_layers_in_one_unit`.
            self._layer_shares = relative_modes
            self._layer_relative_sizes = all(relative_modes.values())
            self._frozen_layer_patches = frozen
            return result
        bindings = self._group_geometry_bindings()
        relative_modes = {}
        self._record_layer_patterns(result, relative_modes, frozen)
        for group in self._prepared_groups():
            geometry = bindings.get(group['solver_name'])
            layer_id = self._item_value(geometry, 'layerGroup')
            slave_id = self._item_value(geometry, 'slaveLayerGroup')
            selected_id = layer_id if layer_id is not None else slave_id
            self._record_far_side_layers(geometry, group['solver_name'],
                                         result, relative_modes, frozen)
            layer = self._collection_item('addLayers/layers', selected_id)
            if layer is None:
                continue
            patch_name = group['solver_name']
            if slave_id is not None and layer_id is None:
                patch_name = f'{patch_name}_slave'
            self._record_layer_patch(
                patch_name, layer, result, relative_modes, frozen)
            self._say_covered_twice(patch_name, layer)
        for surface, patch_name in self._drawn_walls():     # DP-7805
            layer = self._collection_item(
                'addLayers/layers', self._item_value(surface, 'layerGroup'))
            if layer is not None:
                self._record_layer_patch(
                    patch_name, layer, result, relative_modes, frozen)
        self._layer_shares = relative_modes
        self._layer_relative_sizes = all(relative_modes.values())
        self._frozen_layer_patches = frozen
        return result

    def frozen_layer_patches(self) -> set:
        """Patches written as ``nSurfaceLayers 0`` by the last dictionary.

        The achieved-layer report otherwise reads a frozen patch as a layer
        addition that failed, which is the opposite of what was asked for.
        """
        if not hasattr(self, '_frozen_layer_patches'):
            self._layer_surfaces()
        return set(getattr(self, '_frozen_layer_patches', ()))

    def requested_layer_counts(self) -> dict[str, int]:
        """Map each patch the last dictionary layers to its ``nSurfaceLayers``.

        DP-492. MEASURED on the audit's S2 case: a group matching
        ``box_inner`` by pattern asked for 3 layers, and the recorded coverage
        read "not recorded" for box_inner, because the request was keyed by
        the dictionary key ``"box_inner"`` while the report looks it up by the
        patch name snappy prints. A quoted key is expanded here to the patches
        it matched when it was written. v13 resolves the keys the same way
        (``layerParameters.C:267-292``): it walks ``layers`` in order and sets
        every patch each key matches, so where two keys match one patch the
        later one's count is the one the mesher uses.
        """
        counts: dict[str, int] = {}
        patterns = None
        for key, entry in (self._layer_surfaces() or {}).items():
            if patterns is None:
                patterns = dict(getattr(self, '_layer_pattern_patches', {}))
            count = int(entry.get('nSurfaceLayers') or 0)
            for name in patterns.get(key, (key,)):
                if count < 0:       # DP-9229: left out, nothing is asked
                    counts.pop(str(name), None)
                else:
                    counts[str(name)] = count
        return counts

    def _canonical_layer_values(self, layer) -> dict | None:
        """Convert every UI thickness model to v13's first+expansion pair.

        Foundation 13 selects one global two-parameter model and permits
        per-patch overrides of those same parameters. Canonicalising all
        groups to first-layer thickness plus expansion ratio preserves mixed
        human input models without emitting unsupported ``thicknessModel``.

        Returns ``None`` for an ``inherit`` group -- the caller must leave the
        patch out of ``layers {}`` -- and a bare ``nSurfaceLayers 0`` for a
        frozen one. Zero layers carry no thickness: v13 reads the key as
        "disable any mesh shrinking and layer addition on any point of this
        patch" (annotated snappyHexMeshDict lines 394-399), so a first-layer
        thickness beside it would describe a stack that is not extruded.
        """
        policy = str(self._item_value(layer, 'layerPolicy', 'grow'))
        if policy == 'inherit':
            return None
        if policy == 'freeze':
            return {'nSurfaceLayers': 0}
        if self._first_layer_height_mode():
            # Plan 50 IP27 (SN-9, DP-6390). One stack for every growing
            # patch, in metres; a group asking for no layers stays frozen.
            if int(self._item_value(layer, 'nSurfaceLayers', 1)) < 1:
                return {'nSurfaceLayers': 0}
            return self._first_layer_height_values()
        model = str(self._item_value(
            layer, 'thicknessModel', 'finalAndExpansion'))
        count = int(self._item_value(layer, 'nSurfaceLayers', 1))
        if count < 1:
            return {'nSurfaceLayers': 0}
        first = float(self._item_value(layer, 'firstLayerThickness', 0.3))
        final = float(self._item_value(layer, 'finalLayerThickness', 0.5))
        total = float(self._item_value(layer, 'thickness', 1.2))
        ratio = float(self._item_value(layer, 'expansionRatio', 1.2))
        minimum = float(self._item_value(layer, 'minThickness', 0.3))
        joined: dict = {}
        if model == 'firstAndOverall':
            try:
                ratio = self._expansion_from_first_total(first, total, count)
            except ValueError as error:             # DP-8885: which group
                group = str(self._item_value(layer, 'groupName', '') or '')
                raise ValueError(
                    f'layer group {group}: {error}' if group
                    else str(error)) from None
        elif model == 'firstAndExpansion':
            pass
        elif model == 'finalAndOverall':
            ratio = self._expansion_from_final_total(final, total, count)
            first = final / (ratio ** max(0, count - 1))
        elif model == 'finalAndExpansion':
            if ratio <= 0:
                raise ValueError('layer expansion ratio must be positive')
            first = final / (ratio ** max(0, count - 1))
        elif model == 'overallAndExpansion':
            if ratio <= 0:
                raise ValueError('layer expansion ratio must be positive')
            denominator = (
                count if abs(ratio - 1.0) < 1e-12
                else (ratio ** count - 1.0) / (ratio - 1.0))
            first = total / denominator
        elif model == 'firstAndRelativeFinal':
            if first <= 0 or final <= 0:
                raise ValueError(
                    'first and final layer thickness must be positive')
            ratio, joined = 1.0, {self._RELATIVE_FINAL: final}
        else:
            raise ValueError(f'unknown layer thickness model: {model}')
        for name, value in (
                ('firstLayerThickness', first),
                ('expansionRatio', ratio),
                ('minThickness', minimum)):
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f'{name} must be positive and finite')
        return {
            'nSurfaceLayers': count,
            'firstLayerThickness': first,
            'expansionRatio': ratio,
            'minThickness': minimum,
            'relativeSizes': bool(
                self._item_value(layer, 'relativeSizes', True)),
            **joined,
        }

    #: DP-7572. The last layer as a share of the wall cell, held beside a
    #: stack until ``_layers_in_one_unit`` turns it into a ratio.
    _RELATIVE_FINAL = 'relativeFinalLayer'

    #: Plan 50 IP27. The minimum stack kept, as a share of the first layer
    #: (``snappy_mapping.MIN_THICKNESS_FRACTION``, DP-2864).
    FIRST_LAYER_MIN_FRACTION = 0.5
    #: The schema keys of the mode, hashed only while it is picked.
    FIRST_LAYER_KEYS = ('firstLayerMode', 'firstLayerHeight',
                        'firstLayerExpansionRatio', 'firstLayerCount')

    def _first_layer_height_mode(self) -> bool:
        """Whether the case sizes snappy layers by a first-layer height."""
        return self._enum_value(self._v(
            'addLayers/firstLayerMode', 'relative')) == 'first_layer_height'

    def _first_layer_height_values(self) -> dict:
        """The layer entry the first-layer-height mode writes (IP27).

        Foundation 13 reads ``relativeSizes`` once for all of
        ``addLayersControls`` and the first-layer thickness plus expansion
        pair per patch (``layerParameters.C``), so absolute metres are
        ``relativeSizes false`` with ``firstLayerThickness`` and
        ``expansionRatio``. ``minThickness`` is then in metres too: half the
        first layer, the share the relative proposal keeps (DP-2864).
        """
        first = float(self._v('addLayers/firstLayerHeight', 0.001))
        ratio = float(self._v('addLayers/firstLayerExpansionRatio', 1.2))
        count = int(self._v('addLayers/firstLayerCount', 5))
        if count < 1:
            raise ValueError('the number of layers must be at least 1')
        minimum = first * self.FIRST_LAYER_MIN_FRACTION
        for name, value in (('first layer height', first),
                            ('layer expansion ratio', ratio)):
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f'the {name} must be positive and finite')
        return {'nSurfaceLayers': count, 'firstLayerThickness': first,
                'expansionRatio': ratio, 'minThickness': minimum,
                'relativeSizes': False}

    def _warn_first_layer_stack(self, d: dict) -> None:
        """Warn where a first-layer-height stack is deeper than its wall cell.

        Plan 50 IP27 (DP-6392). snappyHexMesh grows layers into the cell at
        the wall (DP-2877), so a stack deeper than that cell is shrunk or
        dropped there. The cell is the block's base cell halved once per
        surface level, and is known only for a patch whose surface level is
        written; where it is not, nothing is guessed. A warning, not a
        refusal: the person may mean it, and the run says what grew.
        """
        if not self._first_layer_height_mode():
            return
        layers = (d.get('addLayersControls') or {}).get('layers') or {}
        plan = self._farfield_coarsening()
        cells = self._patch_wall_cells(d, int(plan['level']) if plan else 0)
        if not cells:
            return
        patterns = dict(getattr(self, '_layer_pattern_patches', {}) or {})
        deep = []
        for key, values in layers.items():
            if 'firstLayerThickness' not in values:
                continue
            first = float(values['firstLayerThickness'])
            ratio = float(values['expansionRatio'])
            stack = sum(first * ratio ** i
                        for i in range(int(values['nSurfaceLayers'])))
            for name in patterns.get(key, (key,)):
                cell = cells.get(str(name))
                if cell is not None and stack > cell:
                    deep.append((str(name), stack, cell))
        if not deep:
            return
        names = ', '.join(name for name, _stack, _cell in deep)
        _name, stack, cell = deep[0]
        self.warn(
            'layers.first_layer_stack_thicker_than_cell',
            f'the layer stack is {stack:.4g} m deep and the cell it grows '
            f'into is {cell:.4g} m on {names}; snappyHexMesh grows layers '
            f'inside the wall cell, so it may grow fewer layers there or '
            f'none; lower the first layer height, the expansion ratio or the '
            f'number of layers, or refine the surface',
            field_id='meshing.layers.first_layer_height',
            requested=round(stack, 12), applied=round(cell, 12))

    #: DP-8186. Why some layers of the last dictionary cannot grow, or ''.
    _layers_never_kept = ''

    def _name_minimum_above_stack(self, layers, relative) -> None:
        """Name the groups whose least thickness is above their whole stack.

        DP-8186. snappyHexMesh grows no layer where the stack is thinner than
        ``minThickness`` (``snappyLayerDriver.C``), so with that above the
        stack asked for it grew none anywhere, and nothing said why. The run
        that grows the layers is refused with it (:meth:`regenerate_stage`).
        """
        from foammesh.core.meshing.layers import total_thickness

        self._layers_never_kept = ''
        patterns = dict(getattr(self, '_layer_pattern_patches', {}) or {})
        found: dict[tuple, list] = {}
        for key, values in layers.items():
            if not (values or {}).get('nSurfaceLayers') or (
                    'minThickness' not in values):
                continue
            least = float(values['minThickness'])
            stack = total_thickness(
                float(values['firstLayerThickness']),
                float(values['expansionRatio']),
                int(values['nSurfaceLayers']))
            if least > stack * (1 + 1e-6):
                found.setdefault(
                    (self._layer_group_names.get(key) or str(key),
                     f'{least:.4g}', f'{stack:.4g}'), []).extend(
                         str(name) for name in patterns.get(key) or (key,))
        if not found:
            return
        unit = ' of the wall cell' if relative else ' m'
        said = '; '.join(
            f'the layers of group {group} are {stack}{unit} thick altogether '
            f'and its Min thickness is {least}{unit}'
            for group, least, stack in found)
        self._layers_never_kept = (
            f'{said[0].upper()}{said[1:]}. snappyHexMesh grows no layers '
            f'thinner than the Min thickness, so none would grow there. Set '
            f'the Min thickness below the thickness of all the layers '
            f'together, or make the layers thicker.')
        self.warn(
            'layers.minimum_above_stack', self._layers_never_kept,
            field_id='addLayers/layers/minThickness',
            requested=list(dict.fromkeys(
                name for names in found.values() for name in names)),
            applied='(no layers)')

    def _base_cell(self) -> float | None:
        """The base cell the surfaces are refined from, in metres."""
        try:
            b, counts = self._derived_block()
            zone = self._fine_zone()
            if zone is not None and zone.method == fine_zone.BANDS:
                base = self._banded_axes(zone)[1]
            else:
                base = min((float(b.xmax) - float(b.xmin)) / counts[0],
                           (float(b.ymax) - float(b.ymin)) / counts[1],
                           (float(b.zmax) - float(b.zmin)) / counts[2])
        except Exception:                                    # noqa: BLE001
            return None
        return base if math.isfinite(base) and base > 0 else None

    def layer_wall_cell(self, walls=(), pattern: str = '',
                        wait: bool = True) -> float | None:
        """The smallest cell at the walls of a layer group, in metres.

        DP-8186. *walls* are the keys of its surfaces, or *pattern* names
        them; a group that holds none yet is given the smallest wall cell of
        the case. ``None`` while there is no base grid to refine from.
        Without *wait* ``NotKnownYet`` is raised for what takes long to read.
        """
        base = self._base_cell()
        if base is None:
            return None
        plan = self._farfield_coarsening()
        walls = {str(key) for key in walls}
        held, every = [], [0]
        patches, matched = {}, set()
        if pattern:
            patches = self.wall_patches()
            try:
                matched = set(matching_patches(
                    pattern, self.known_patch_names()))
            except PatternError:
                pass
            if matched & {*(face for face, _ in BOUNDARY_FACES),
                          BACKGROUND_PATCH_GROUP}:
                held.append(0)          # the block's faces have base cells
        volumes = self._volume_levels_at_walls(wait)
        for key, row in self._elements('geometry').items():
            if self._item_value(row, 'gType') != 'surface':
                continue
            group = self._collection_item(
                'castellation/refinementSurfaces',
                self._item_value(row, 'castellationGroup'))
            level = 0 if group is None else int(self._item_value(
                self._item_element(group, 'surfaceRefinement'),
                'minimumLevel', 0) or 0)
            level = max(level, volumes.get(str(key), 0))
            every.append(level)
            if (not matched.isdisjoint(patches.get(str(key), ()))
                    if pattern else str(key) in walls):
                held.append(level)
        return base / 2 ** (
            max(held or every) + (int(plan['level']) if plan else 0))

    def _volume_levels_at_walls(self, wait: bool = True) -> dict:
        """``{surface row key: the level the volume refinements give there}``."""
        asked = self.volume_levels_asked()
        return {} if asked is None else asked.answer(wait)

    def reads_wall_cells(self) -> bool:
        """Whether the dictionaries hold a layer thickness that is worked out
        from the cell at the wall."""
        rows = list(self._elements('addLayers/layers').values())
        return bool(rows) and (self._first_layer_height_mode() or any(
            not self._item_value(row, 'relativeSizes', True)
            or str(self._enum_value(self._item_value(row, 'thicknessModel')))
            == 'firstAndRelativeFinal' for row in rows))

    def volume_levels_asked(self, skins: dict | None = None,
                            bodies: dict | None = None):
        """What the levels of the volumes at the walls are made of, with no
        triangle read yet, or ``None`` where no volume refines.

        DP-8229. From the triangles the case holds, so that a page, a command
        and the writer all read the same. DP-8223. *skins* carries what was
        read of them to the next builder. DP-8859. With *bodies*, the
        triangles of each prepared file by its geometry id, every volume the
        run refines is asked for, those that follow a span as well; a region
        on an imported body is written on that body's file.
        """
        from foammesh.core.geometry.touching_walls import triangles_of

        from .volume_level_at_walls import Question, Skin, Volume, Wall

        base = self._base_cell()
        if base is None:
            return None
        rows = self._elements('geometry')
        skins = {} if skins is None else skins
        sides, sizes, bounding = {}, {}, str(self._bounding_hex6_key())
        for key, row in rows.items():
            if self._item_value(row, 'gType') == 'surface':
                sides.setdefault(str(self._item_value(row, 'volume')),
                                 []).append((str(key), row))

        def drawn(volume):
            found = None if volume is None else self.drawn_shape_triangles(
                self._drawn_shape(volume), 1e4 * base)
            if found is None:
                return None
            name = 'drawn', found.tobytes()
            sizes[name] = len(found)
            skins.setdefault(name, Skin(found))
            return name

        def skin(row):
            path = self._item_value(row, 'path')
            read = getattr(self.db, 'geometryPolyData', None)
            if not path or read is None:
                return drawn(self._owning_volume(row))
            try:
                held = read(path)
            except KeyError:
                return None
            if held is None or not held.GetNumberOfCells():
                return None
            # An edit gives the row another object, with a later time.
            name = str(path), held.GetMTime()
            sizes[name] = held.GetNumberOfCells()
            skins.setdefault(name, Skin(lambda: triangles_of(held)))
            return name

        def body(key):
            import numpy as np

            parts = tuple(part for part in (
                skin(row) for _key, row in sides.get(str(key), ()))
                if part is not None)
            if len(parts) < 2:
                return parts[0] if parts else None
            skins.setdefault(parts, Skin(lambda: np.concatenate(
                [skins[part].triangles for part in parts])))
            return parts

        def staged(row):
            whole = str(self._item_value(row, 'geometryId', '') or '').strip()
            if whole not in (bodies or {}):
                return None
            name = 'staged', whole
            sizes[name] = len(bodies[whole])
            skins.setdefault(name, Skin(bodies[whole]))
            return name

        volumes = []
        for key, row in rows.items():
            refinement = (self._collection_item(
                'castellation/refinementVolumes',
                self._item_value(row, 'castellationGroup'))
                if self._item_value(row, 'gType') == 'volume'
                and str(key) != bounding else None)
            if refinement is None:
                continue
            mode = str(self._enum_value(
                self._item_value(refinement, 'mode', 'inside')))
            # The level of a span follows the gap, not the place.
            span = mode in self._SPAN_MODES
            if (span and bodies is None or mode != 'distance' and
                    self._item_value(row, 'shape')
                    in self._OPEN_PRIMITIVE_SHAPES):
                continue
            said, self.warnings = self.warnings, []
            try:
                bands = self._refinement_bands(refinement, '', mode)
            except ValueError:
                continue            # refused, by name, where it is written
            finally:
                self.warnings = said
            if any(level for _distance, level in bands):
                name = staged(row) or body(key) or drawn(row)
                if name is not None:
                    volumes.append((mode, tuple(map(tuple, bands)), name, int(
                        self._item_value(refinement, 'cellsAcrossSpan', 5))
                        if span else 0))
        if not volumes:
            return None
        walls = []
        for key, own in sides.items():
            whole, volume = body(key), self._owning_volume(own[0][1])
            zone = volume is not None and str(self._enum_value(
                self._item_value(volume, 'cfdType'))) == 'cellZone'
            walls += [(name, side, whole, zone) for name, side in (
                (name, skin(row)) for name, row in own) if side is not None]
        seeds = tuple(tuple(map(float, region.vector('point')))
                      for region in self._elements('region').values())
        base = float(f'{base:.6g}')
        return Question(
            (base, seeds, tuple(volumes), tuple(walls)),
            {name: Wall(skins[side], skins[whole], zone)
             for name, side, whole, zone in walls},
            [Volume(mode, bands, skins[name], across)
             for mode, bands, name, across in volumes],
            base, seeds, sum(sizes.values()))

    def _patch_wall_cells(self, d: dict, raised: int = 0) -> dict:
        """``{patch: the cell at its wall in metres}``, where it is known.

        The cell of the lower surface level: snappyHexMesh refines a wall to
        its higher one only where neighbouring cells see it bend by more than
        the resolve feature angle, at an edge or a corner. MEASURED on a
        sphere with levels 1 and 3: its cells were those of level 1, and the
        thicknesses worked out from level 3 were four times wrong.

        *raised*: by how much the levels of *d* are above those set.
        """
        base = self._base_cell()
        if base is None:
            return {}
        levels: dict[str, int] = {}

        def top(entry):
            level = entry.get('level') if isinstance(entry, dict) else None
            if isinstance(level, (list, tuple)) and len(level) == 2:
                return int(level[0])
            return None

        surfaces = ((d.get('castellatedMeshControls') or {})
                    .get('refinementSurfaces') or {})
        for name, entry in surfaces.items():
            if top(entry) is not None:
                levels[str(name)] = top(entry)
            for region, sub in ((entry or {}).get('regions') or {}).items():
                if top(sub) is not None:
                    levels[str(region)] = top(sub)
        # DP-6485. A patch is named by the geometry block's region rename
        # (``regions { <source> { name <patch>; } }``), while the surface is
        # keyed by its own name and its ``regions`` by the source region. A
        # patch takes its source region's level, else its surface's.
        for name, entry in (d.get('geometry') or {}).items():
            renames = (entry.get('regions') or {}) \
                if isinstance(entry, dict) else {}
            surface = surfaces.get(name) or {}
            for region, sub in renames.items():
                patch = sub.get('name') if isinstance(sub, dict) else None
                level = top(((surface.get('regions') or {}).get(region)))
                if level is None:
                    level = top(surface)
                if patch and level is not None:
                    levels[str(patch)] = level
        volumes = self._volume_levels_at_walls()
        if volumes:
            rows = self._elements('geometry')
            own = {str(self._item_value(row, 'volume')): volumes[str(key)]
                   for key, row in rows.items() if str(key) in volumes}
            there = [(patch, volumes.get(key)) for patch, key in
                     self._group_geometry_binding_keys().items()]
            there += [(patch, own.get(str(self._item_value(row, 'volume'))))
                      for row, patch in self._drawn_walls()]
            for patch, level in there:
                if level:
                    levels[str(patch)] = max(
                        levels.get(str(patch), 0), level + raised)
        return {name: base / 2 ** level for name, level in levels.items()}

    def _layers_in_one_unit(self, entries, castellated) -> None:
        """Put every layer stack into the one unit the dictionary has.

        DP-7572. The first layer of 'First and relative final' is a length
        and the last a share of the cell at the wall; their ratio was taken
        as if both were one unit, so 0.002 m and 0.4 of a 0.05 m cell asked
        for layers 14 times thicker each. The wall cell joins them.

        DP-8134. v13 reads ``relativeSizes`` once (``layerParameters.C:106``).
        Where some groups hold lengths and others shares, the lengths are
        written as they were typed and the shares as lengths, each from the
        cell at its own wall.

        A first layer typed as a length is written as one. As a share of one
        cell it was wrong on every wall that has more than one size of them:
        2 mm came out as 8.4 mm on a sphere with levels 1 and 3.
        """
        if any(self._RELATIVE_FINAL in values for values in entries.values()):
            self._layer_relative_sizes = False
        lengths = not self._layer_relative_sizes
        shares = [key for key, share in self._layer_shares.items()
                  if lengths and share]
        marked = [key for key, values in entries.items()
                  if self._RELATIVE_FINAL in values]
        if not marked and not shares:
            return
        # The far field, where it is coarsened, raises every surface level
        # after this (`_refine_coarse_farfield`).
        plan = self._farfield_coarsening()
        raised = int(plan['level']) if plan else 0
        base = self._base_cell()
        cells = self._patch_wall_cells({
            'geometry': self._geometry_dictionary(),
            'castellatedMeshControls': castellated})
        patterns = dict(getattr(self, '_layer_pattern_patches', {}) or {})

        def cell_at(name, key) -> float:
            if base is None:
                raise ValueError(
                    f'the layers of {key} have a thickness that is a share '
                    f'of the cell at the wall, beside one that is a length, '
                    f'and the size of that cell is not known. Set the base '
                    f'grid first, or give both in one unit')
            # A wall with no level has base cells; the far side of a pair
            # has the cells of its front.
            name = str(name)
            return cells.get(name, cells.get(
                name.removesuffix('_slave'), base)) / 2 ** raised

        for key in marked:
            values = entries[key]
            share = values.pop(self._RELATIVE_FINAL)
            layers, first = values['nSurfaceLayers'], values[
                'firstLayerThickness']
            if layers == 1 and lengths and key not in shares:
                continue
            # Over walls of several sizes the smallest cell counts, so the
            # stack fits all of them.
            cell = min(cell_at(name, key)
                       for name in patterns.get(key) or (key,))
            if layers > 1:
                values['expansionRatio'] = (
                    share * cell / first) ** (1.0 / (int(layers) - 1))
            if key in shares:
                values['minThickness'] *= cell
        rest = [key for key in shares if key not in marked]
        if not rest:
            return
        written, sizes = dict(entries), {}
        entries.clear()
        for key, values in written.items():
            entries[key] = values
            if key not in rest:
                continue
            by_name = {str(name): cell_at(name, key)
                       for name in patterns.get(key) or (key,)}

            def in_metres(cell, values=values):
                return dict(values, firstLayerThickness=values[
                    'firstLayerThickness'] * cell,
                    minThickness=values['minThickness'] * cell)
            sizes.update(by_name)
            smallest = min(by_name.values())
            entries[key] = in_metres(smallest)
            for name, cell in by_name.items():
                # The last key that names a patch is the one v13 uses, so a
                # wall of the pattern with other cells follows it; one with
                # an entry of its own keeps that.
                if cell != smallest and name not in written:
                    entries[name] = in_metres(cell)
        cells_said = ' to '.join(f'{cell:.4g} m' for cell in dict.fromkeys(
            (min(sizes.values()), max(sizes.values()))))
        self.warn(
            'layers.shares_written_as_lengths',
            f'the layer thicknesses of {", ".join(sizes)} are shares of the '
            f'cell at the wall and those of another layer group are lengths; '
            f'snappyHexMesh reads one kind, so these were written as '
            f'lengths, from a cell of {cells_said}',
            field_id='addLayers/layers', severity='info')

    @staticmethod
    def _expansion_from_first_total(
            first: float, total: float, count: int) -> float:
        from foammesh.core.meshing.layers import expansion_for_first_and_overall
        return float(expansion_for_first_and_overall(first, total, count))

    @staticmethod
    def _expansion_from_final_total(
            final: float, total: float, count: int) -> float:
        if min(final, total) <= 0 or count < 1:
            raise ValueError(
                'final, overall must be positive and layer count non-zero')
        if count == 1:
            if not math.isclose(final, total, rel_tol=1e-8, abs_tol=1e-12):
                raise ValueError(
                    'one layer requires final thickness equal overall thickness')
            return 1.0

        def stack(ratio):
            first = final / ratio ** (count - 1)
            if math.isclose(ratio, 1.0, abs_tol=1e-12):
                return first * count
            return first * (ratio ** count - 1.0) / (ratio - 1.0)

        lo, hi = 0.01, 100.0
        lower, upper = stack(lo), stack(hi)
        if not min(lower, upper) <= total <= max(lower, upper):
            raise ValueError(
                'final and overall thickness do not define a valid layer stack')
        increasing = upper > lower
        for _ in range(240):
            mid = (lo + hi) / 2.0
            value = stack(mid)
            if math.isclose(value, total, rel_tol=1e-10, abs_tol=1e-12):
                return mid
            if (value < total) == increasing:
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2.0

    #: Plan 31. The optional per-entry keys OpenFOAM 13 reads out of a
    #: ``geometry`` entry, in the order the annotated dictionary lists them.
    #: MEASURED on OpenFOAM 13: ``tolerance`` and ``maxTreeDepth`` are read by
    #: ``triSurfaceSearch.C:154,160`` -- the search object
    #: ``triSurface_searchableSurface.C:330`` builds from this same dict --
    #: and ``scale``/``minQuality`` by
    #: ``triSurface_searchableSurface.C:347,359``. All four are
    #: ``readIfPresent``, so an unwritten key is the OpenFOAM default and the
    #: dictionary is unchanged.
    _SURFACE_SEARCH_OPTIONS = ('tolerance', 'maxTreeDepth', 'scale',
                               'minQuality')

    #: Suffix for the raw surface a ``withGaps`` entry wraps. The wrapper
    #: keeps the name, because ``refinementSurfaces``, ``refinementRegions``
    #: and the patch-identity sidecar all address a surface by it.
    _GAP_BASE_SUFFIX = '_gapBase'

    def _tri_surface_type(self) -> str:
        """The searchable-surface class the staged surfaces are declared as.

        F-18. ``triSurface`` is the type name the OpenFOAM 13 class declares
        and the name every shipped dictionary uses; ``triSurfaceMesh`` is a
        compatibility entry in the run-time selection table that constructs
        the same surface.

        Plan 31 adds the second answer. ``closedTriSurface`` is the same
        surface with ``hasVolumeType()`` forced true
        (``closedTriSurface.H:112-115``), which is the only thing that lets a
        surface with pinholes serve an inside/outside refinement region
        (``refinementRegions.C:59,117``) or a ``zoneInside`` cellZone
        (``surfaceZonesInfo.C:96``) instead of being warned about in a log and
        dropped. The user has to assert it, because OpenFOAM will not: for a
        genuinely watertight surface ``triSurface::hasVolumeType()`` already
        returns true on its own (``triSurface_searchableSurface.C:637-651``),
        so this switch only ever matters for the imperfect case.
        """
        declaration = self._enum_value(
            self._v('snappyGeometry/triSurfaceDeclaration', 'asImported'))
        return ('closedTriSurface' if declaration == 'assumeClosed'
                else 'triSurface')

    def _refuse_surface_scale(self) -> None:
        """DP-7566. A surface scale factor other than 1 is not written.

        snappyHexMesh alone would apply it. The base grid, the feature
        edges, the region points and the cell sizes are all measured on the
        surface as it was imported, so a factor of 0.001 gave a mesh of the
        empty base grid and 2 a mesh cut off by it.
        """
        scale = self._v('snappyGeometry/scale', None)
        if scale is None or str(scale).strip() == '':
            return
        try:
            if abs(float(scale) - 1.0) <= 1e-12:
                return
        except (TypeError, ValueError):
            pass
        raise ValueError(
            f'the Surface scale factor is {scale}, which would resize the '
            f'surfaces and leave the base grid, the feature edges, the region '
            f'points and the cell sizes as they are, so the mesh would not '
            f'fit the geometry. Clear it (3. Regions, Expert settings) and '
            f'scale the geometry itself on the Geometry page, or import the '
            f'file again with the unit it was drawn in')

    def _surface_search_options(self) -> dict:
        """The search options the user set, and only those."""
        options: dict[str, object] = {}
        self._add_optional(options, 'snappyGeometry',
                           self._SURFACE_SEARCH_OPTIONS)
        return options

    def _gap_width(self):
        """The ``withGaps`` gap, or ``None`` when gap detection is off.

        MEASURED on OpenFOAM 13, ``withGaps_searchableSurface.C:197,200``: a
        ``withGaps`` entry reads ``gap`` (a length) and ``surface`` (the name
        of another entry) and reports a pierce as a hit only when two probes
        offset by the gap both hit. That is what stops snappyHexMesh
        threading cells through a louvre slat or a door seal that the base
        grid is too coarse to see.
        """
        if not self._bool('snappyGeometry/gapDetection'):
            return None
        gap = self._v('snappyGeometry/gapWidth')
        if gap is None or str(gap).strip() == '':
            return None
        try:
            width = float(gap)
        except (TypeError, ValueError):
            return None
        return width if width > 0 else None

    def _cylinder_bore(self, geometry) -> float:
        """The cylinder's Inner R (0 = solid or a row from before LY13)."""
        try:
            return float(self._item_value(geometry, 'innerRadius', 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    def _annulus_entry(self, name, geometry, p1, p2) -> dict:
        from foammesh.core.geometry.annulus import annulus_triangles, stl_text

        triangles = annulus_triangles(
            p1, p2, float(self._item_value(geometry, 'radius', 1.0)),
            self._cylinder_bore(geometry))
        file_name = f'{name}_annulus.stl'
        if self.case_dir:
            folder = Path(self.case_dir) / 'constant' / 'triSurface'
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / file_name
            temporary = target.with_suffix('.stl.tmp')
            temporary.write_text(stl_text(name, triangles), encoding='utf-8')
            replace_retrying(temporary, target)
        return {'type': 'triSurface', 'file': f'"{file_name}"'}

    def _geometry_dictionary(self) -> dict:
        data: dict[str, dict] = {}
        surface_type = self._tri_surface_type()
        search_options = self._surface_search_options()
        gap = self._gap_width()
        for whole in self._whole_files():
            data[whole] = {'type': surface_type, 'file': f'"{whole}.stl"',
                           **search_options}
        for surface in self.surfaces:
            entry: dict[str, object] = {
                'type': surface_type,
                'file': f'"{surface["file"]}"',
            }
            entry.update(search_options)
            if surface.get('groups'):
                groups = self._surface_groups(surface)
                # R141. Every solid a group covers is renamed onto that
                # group's patch. A merged boundary listed only its first
                # member here, so the second solid had no entry, kept its own
                # name, and snappy published it as a patch the user never
                # named -- `surface_<uuid>_wall_bore`, 1,080 faces, beside the
                # `wall` that was supposed to contain it.
                entry['regions'] = {
                    foam_word(region): {'name': group['solver_name']}
                    for group in groups
                    for region in (group.get('source_regions') or
                                   (group['source_region'],))
                }
            if gap is None:
                data[surface['name']] = entry
            else:
                # Plan 31. The wrapper takes the name, and the raw surface is
                # defined *before* it: ``searchableSurfaceList.C:90-120``
                # constructs the entries in dictionary order and registers
                # each under its key, and ``withGaps`` resolves ``surface`` by
                # ``io.db().lookupObject`` in its own constructor
                # (``withGaps_searchableSurface.C:200-203``), so a wrapper
                # written first would look up a surface that does not exist
                # yet. ``regions`` stays on the wrapper because
                # ``withGaps::regions()`` forwards to the wrapped surface
                # (``withGaps_searchableSurface.H:130-139``), so the patch names
                # resolve there and nothing downstream has to know a wrapper
                # is in the way.
                base = f'{surface["name"]}{self._GAP_BASE_SUFFIX}'
                while base in data:
                    base += '_'
                base_entry = dict(entry)
                base_entry.pop('regions', None)
                data[base] = base_entry
                wrapper: dict[str, object] = {
                    'type': 'withGaps',
                    'gap': gap,
                    'surface': base,
                }
                if 'regions' in entry:
                    wrapper['regions'] = entry['regions']
                data[surface['name']] = wrapper

        bounding = self._bounding_hex6_key()
        # DP-668: a shape whose surface a surface group refines is needed in
        # ``geometry{}`` even when the volume itself asks for nothing.
        surface_bound = {key for key, *_rest
                         in self._bound_closed_primitive_surfaces()}
        # DP-7563: and one whose surface was given a role.
        surface_bound |= self._shapes_with_a_face_role()
        surface_bound |= {str(self._item_value(surface, 'volume'))
                          for surface, _patch in self._drawn_walls()}
        drawn: dict[str, str] = {}
        for geometry_id, geometry in self._elements('geometry').items():
            if self._item_value(geometry, 'gType') != 'volume':
                continue
            group_id = self._item_value(geometry, 'castellationGroup')
            cfd_type = self._item_value(geometry, 'cfdType', 'none')
            if (group_id is None and cfd_type == 'none'
                    and str(geometry_id) not in surface_bound):
                continue
            if bounding is not None and str(geometry_id) == str(bounding):
                continue  # DP-577: only a real hex6 is taken as the block
            shown = str(self._item_value(
                geometry, 'name', f'volume_{geometry_id}'))
            name = shape_word(shown)
            if name in drawn:
                # DP-7565. The second would take the first one's place.
                raise ValueError(
                    f'the shapes {drawn[name]} and {shown} are both written '
                    f'as {name}, so only one of them would be meshed; rename '
                    'one of them')
            shape = self._item_value(geometry, 'shape')
            if shape in self._DRAWN_SHAPES:
                drawn[name] = shown
            try:
                p1 = list(geometry.vector('point1'))
                p2 = list(geometry.vector('point2'))
            except Exception:
                p1 = p2 = None
            if shape in {'hex', 'hex6'} and p1 is not None:
                data[name] = {
                    'type': 'searchableBox',
                    'min': p1,
                    'max': p2,
                }
            elif shape == 'sphere' and p1 is not None:
                data[name] = {
                    'type': 'searchableSphere',
                    'centre': p1,
                    'radius': self._item_value(geometry, 'radius', 1.0),
                }
            elif (shape == 'cylinder' and p1 is not None
                  and self._cylinder_bore(geometry) > 0):
                # LY13-D3 (A-088a). searchableCylinder is solid-only, so a
                # hollow cylinder is a closed tessellation staged as a STL.
                data[name] = self._annulus_entry(name, geometry, p1, p2)
            elif shape == 'cylinder' and p1 is not None:
                data[name] = {
                    'type': 'searchableCylinder',
                    'point1': p1,
                    'point2': p2,
                    'radius': self._item_value(geometry, 'radius', 1.0),
                }
            elif shape in self._OPEN_PRIMITIVE_SHAPES and p1 is not None:
                data[name] = self._open_primitive_entry(geometry, shape, p1, p2)
        # Plan 37 UF14. The farfield is written last, under its own key, and
        # only when there is one, so a project without it writes the bytes it
        # always wrote.
        farfield = self._cut_farfield()
        if farfield is not None:
            from foammesh.core.mesh.snappy_farfield import GEOMETRY_KEY
            if GEOMETRY_KEY in data:
                raise ValueError(
                    f'farfield: a surface or shape is already called '
                    f'{GEOMETRY_KEY}, the name the farfield patch takes; '
                    'rename it or turn the farfield off')
            data[GEOMETRY_KEY] = farfield.geometry_entry()
        return data

    #: Plan 31. The three OpenFOAM 13 searchable surfaces that describe an
    #: open surface rather than a closed volume. None of them overrides
    #: ``hasVolumeType()``, so the base ``searchableSurface`` false stands and
    #: an inside/outside refinement region built on one is warned about and
    #: dropped (``refinementRegions.C:59,117``). They are refinement
    #: *surfaces*, and ``_open_primitive_refinement_surfaces`` is where they
    #: go.
    _OPEN_PRIMITIVE_SHAPES = ('plane', 'disk', 'plate')
    #: DP-8865. Every shape written under its own name; a ``hex6`` is one.
    _DRAWN_SHAPES = ('hex6', 'hex', 'sphere', 'cylinder',
                     *_OPEN_PRIMITIVE_SHAPES)

    def _open_primitive_entry(self, geometry, shape: str, p1, p2) -> dict:
        """One ``geometry`` entry for a plane, disk or plate.

        The keys are OpenFOAM 13's, read out of its source rather than out of
        documentation:

        * ``plane`` -- ``planeType``/``point``/``normal``, read by
          ``Foam::plane(dict)`` at ``plane.C:123-146``. ``pointAndNormal`` is
          the only one of the three plane types (the others being
          ``planeEquation`` and ``embeddedPoints``) that this program's two
          stored vectors can express, so it is written explicitly rather than
          left to a default that does not exist -- ``planeType`` is a plain
          ``lookup`` and its absence is a FatalError.
        * ``disk`` -- ``origin``/``normal``/``radius``,
          ``disk_searchableSurface.C:179-181``.
        * ``plate`` -- ``origin``/``span``, ``plate_searchableSurface.C:257``.
          v13 requires exactly one zero component in the span, which names the
          plate's normal direction; that is checked before writing, because
          the alternative is a FatalError inside a meshing run.

        ``point1`` is the origin in every case and ``point2`` carries the
        normal or the span, which is why the two shapes share one stored pair
        with the box and the cylinder.
        """
        if shape == 'plane':
            return {
                'type': 'plane',
                'planeType': 'pointAndNormal',
                'point': p1,
                'normal': p2,
            }
        if shape == 'disk':
            return {
                'type': 'disk',
                'origin': p1,
                'normal': p2,
                'radius': self._item_value(geometry, 'radius', 1.0),
            }
        name = str(self._item_value(geometry, 'name', 'plate'))
        span = [float(value) for value in p2]
        # MEASURED on OpenFOAM 13, ``plate_searchableSurface.C:59-85``:
        # ``calcNormal`` demands "two positive and one zero entry" and calls
        # FatalError on a negative component or on a second zero one. A
        # FatalError inside a meshing run is a dead stage with the reason in a
        # log; said here, it is still something the user can fix.
        if sum(1 for value in span if value == 0.0) != 1 or min(span) < 0.0:
            self.warn(
                'geometry.plate.span_not_planar',
                f'the plate {name} has a span of {span}: OpenFOAM needs two '
                f'positive entries and exactly one zero one — the zero names '
                f'the direction the plate faces — and refuses to build the '
                f'surface otherwise',
                field_id='geometry', requested=span, severity='error')
        return {
            'type': 'plate',
            'origin': p1,
            'span': p2,
        }

    #: The four ``refinementRegions`` modes that ask a shell which side of
    #: itself a point is on. MEASURED on OpenFOAM 13,
    #: ``refinementRegions.C:54-70`` and ``:110-125``: each of the four tests
    #: ``hasVolumeType()`` and warns "Shell .. is not closed so testing for
    #: '<mode>' may fail" when the answer is no. ``distance`` is deliberately
    #: not in this list -- it only measures distance to the surface and works
    #: on an open one.
    _VOLUME_TYPE_MODES = ('inside', 'outside', 'insideSpan', 'outsideSpan')

    def _open_primitive_refinement_surfaces(self) -> dict:
        """``refinementSurfaces`` rows for the open shapes that asked for a side.

        A closed primitive earns a ``refinementRegions`` entry in any mode:
        snappy can ask it which side of itself a cell centre is on. A plane,
        disk or plate can only be asked how far away it is, so a *distance*
        region on one is perfectly good and is written like any other. It is
        the four volume-type modes that have nowhere to go, and the honest
        translation of "refine inside this plane" is "refine the cells this
        plane cuts" -- a ``refinementSurfaces`` row with a level.

        Doing that rather than writing the region anyway is the difference
        between the shape doing something and snappyHexMesh warning "Shell ..
        is not closed so testing for 'inside' may fail" into a log nobody
        reads and then refining on an answer nobody checked.

        The level is the group's ``volumeRefinementLevel``: it is the one
        level a volume row can express, and a surface refinement takes a
        minimum and a maximum, so it is written as both.

        DP-7560. The faces are kept as an *internal* faceZone named after the
        shape's surface row, as DP-668 keeps a box's: a row with a level and
        no faceZone is a boundary to snappyHexMesh, and a plane across a duct
        cut the outlet and half the cells away. Only the blocking-baffle role
        makes a wall of the shape.

        DP-7563. A shape whose surface was given a role is written for the
        role alone, at level (0 0), when no group refines it.
        """
        result: dict[str, dict] = {}
        shapes = list(self._open_shapes())
        intent = self._surface_intent() if shapes else None
        for _key, geometry, name, surface_key, surface_name in shapes:
            shape = self._item_value(geometry, 'shape')
            level = None
            refinement = self._collection_item(
                'castellation/refinementVolumes',
                self._item_value(geometry, 'castellationGroup'))
            mode = None if refinement is None else self._enum_value(
                self._item_value(refinement, 'mode', 'inside'))
            # A distance ramp needs no translation: it stayed in
            # ``refinementRegions`` where the user put it.
            if mode in self._VOLUME_TYPE_MODES:
                try:
                    level = int(self._item_value(
                        refinement, 'volumeRefinementLevel', 1))
                except (TypeError, ValueError):
                    level = 1
            role = self._open_shape_role(
                intent, surface_key, surface_name, shape)
            if role is None and level is None:
                continue
            baffle = role == 'blockingBaffle'
            if level is not None:
                # Silence here would be the old failure mode: the user asks
                # for everything inside a shape, gets something else, and
                # nothing anywhere says the request was changed.
                self.warn(
                    'refinement.open_primitive.mode_translated',
                    f'{name} is a {shape}, which is an open surface: '
                    f'snappyHexMesh cannot tell inside from outside for it, '
                    f'so the "{mode}" refinement was written as a refinement '
                    f'of the cells the shape cuts, at level {level}. '
                    + ('Its faces are a wall with two sides, as its role asks'
                       if baffle else
                       f'Its faces are kept inside the mesh (faceZone '
                       f'{surface_name}); they are not a wall')
                    + '. Use mode distance for a band around it, or a closed '
                    'shape to refine a volume',
                    field_id='castellation/refinementVolumes',
                    requested=mode, applied='surface refinement',
                    severity='warning')
            entry: dict[str, object] = {
                'level': [level or 0, level or 0],
                'faceZone': shape_word(surface_name),
                'faceType': 'baffle' if baffle else 'internal'}
            if baffle:
                entry['patchInfo'] = {'type': 'wall'}
            result[shape_word(name)] = entry
        return result

    def _open_shapes(self):
        """``(key, row, name, surface key, surface name)`` of each drawn
        plane, disk and plate; the surface key is ``None`` without a row."""
        elements = self._elements('geometry')
        surfaces = {}
        for key, row in elements.items():
            if self._item_value(row, 'gType') == 'surface':
                surfaces.setdefault(str(self._item_value(row, 'volume')),
                                    (key, row))
        bounding = self._bounding_hex6_key()
        for key, row in elements.items():
            if self._item_value(row, 'gType') != 'volume' or self._item_value(
                    row, 'shape') not in self._OPEN_PRIMITIVE_SHAPES:
                continue
            if bounding is not None and str(key) == str(bounding):
                continue  # DP-577: only a real hex6 is taken as the block
            name = str(self._item_value(row, 'name', f'volume_{key}'))
            surface_key, surface = surfaces.get(str(key), (None, None))
            label = f'{name}_surface' if surface is None else str(
                self._item_value(surface, 'name', f'{name}_surface'))
            yield str(key), row, name, surface_key, label

    #: DP-7563. The roles a drawn shape's own faces can be given.
    _SHAPE_FACE_ROLES = ('internalFace', 'jumpSurface', 'blockingBaffle')

    def _shapes_with_a_face_role(self) -> set:
        """The volumes whose drawn surface was given a role of its own.

        DP-7563: such a shape is needed in ``geometry{}`` with no group."""
        drawn = [(str(key), row) for key, row
                 in self._elements('geometry').items()
                 if self._item_value(row, 'gType') == 'surface'
                 and self._item_value(row, 'shape')
                 in self._OPEN_PRIMITIVE_SHAPES + self._CLOSED_PRIMITIVE_SHAPES]
        if not drawn:
            return set()
        intent = self._surface_intent()
        return {str(self._item_value(row, 'volume')) for key, row in drawn
                if intent.role(key) in self._SHAPE_FACE_ROLES}

    def _open_shape_role(self, intent, surface_key, label, shape):
        """The role a plane, disk or plate was given, ``None`` when none was.

        DP-7563. A fan, baffle or internal face stated on a drawn shape was
        accepted and never read. The boundary every new row starts as is no
        statement; one a person made is refused with its reason, for these
        shapes are drawn inside the mesh and bound nothing.
        """
        if surface_key is None:
            return None
        from foammesh.db import surface_intent as model

        role = intent.role(surface_key)
        if role in self._SHAPE_FACE_ROLES and (
                intent.state(surface_key) != model.UNRESOLVED):
            return role
        if role is None or (
                role == model.EXTERNAL
                and intent.origin(surface_key) not in model.STATED_ORIGINS):
            return None
        remedy = ('Give it the role Internal face, Jump surface or Blocking '
                  'baffle, or import the surface.')
        if role in self._SHAPE_FACE_ROLES:
            raise SurfaceRoleRefusal(
                label, intent.issue(surface_key) or 'its role is not complete',
                'Complete its role in the surface settings, then mesh again.')
        raise SurfaceRoleRefusal(
            label, f'the surface of a drawn {shape} lies inside the mesh and '
            + ('cannot be an external boundary' if role == model.EXTERNAL
               else 'cannot be the interface between two regions'), remedy)

    def _registered_surface_names(self) -> dict:
        """Configuration surface name -> the key ``geometry{}`` registers (R139).

        An imported body is registered in ``geometry{}`` under the staged file
        it was published as -- ``surface_<prepared uuid>`` -- and never under
        the display name the GUI shows. The bridge between the two stores is
        the one ``_group_geometry_bindings`` already uses: the prepared group
        names match the configuration surface names.
        """
        result: dict[str, str] = {}
        for surface in self.surfaces:
            registered = surface['name']
            for group in self._surface_groups(surface):
                for key in ('display_name', 'solver_name', 'source_region'):
                    value = str(group.get(key) or '').strip()
                    if value:
                        result.setdefault(value.casefold(), registered)
        return result

    def _registered_volume_name(self, geometry_id, name, registered,
                                volume=None):
        """The ``geometry{}`` key a volume refinement has to be written under (R139).

        Primitive volumes -- searchableBox, sphere, cylinder -- are registered
        under their display name, so that name is the answer. An imported body
        is not registered at all: only the tri-surfaces published from it are,
        under ``surface_<prepared uuid>``. Resolve through the surfaces that
        belong to this volume, and answer ``None`` when nothing in
        ``geometry{}`` can be named -- an unresolvable region must not be
        written, because snappyHexMesh drops unmatched entries with a warning
        in a log nobody reads and meshes on as though the run were clean.

        DP-476. That resolution used to go by *name*: the display name of a
        child surface row, looked up against the display names of the
        published groups. Those are two stores, and the GUI lets the user
        rename in one of them. MEASURED on the campaign's own cases, where
        every surface is renamed ``<model>_wall<N>`` on the Geometry page:

        * ``annulus`` -- volume ``annulus`` (body ``d01828bf``), child surface
          renamed ``annulus_wall1``, published group still ``annulus``. No
          name matched, the level-2 inside region was dropped, and the GUI
          reported "1 volume(s) at level 2, inside" applied and verified with
          no gap filed.
        * ``baffled_chamber`` -- worse than dropped. The upstream volume
          resolved to nothing, and the downstream volume matched the one row
          the rename had missed, the interface
          ``baffled_chamber_downstream_to_baffled_chamber_upstream``, so its
          distance ramp was written around the *baffle* rather than around
          the body that asked for it. That entry was the only
          ``refinementRegions`` row in the case and it looked like a working
          one.

        The bridge that does not depend on a name is already in both stores:
        the volume row carries ``geometryId``, and the published surface
        carries the same id under ``geometry_id`` -- it is the id the
        ``geometry{}`` key is spelled out of (``surface_<geometryId>``). Ask
        that first, and keep the name walk after it for the rows that predate
        the id.
        """
        if shape_word(name) in registered:
            return shape_word(name)
        body = str(self._item_value(volume, 'geometryId', '') or '').strip()
        if body:
            by_body = {surface['name'] for surface in self.surfaces
                       if str(surface.get('geometry_id') or '').strip() == body
                       and surface['name'] in registered}
            # One body publishes one staged surface. Two would be a key this
            # code cannot choose between, and guessing is what R139 was.
            if len(by_body) == 1:
                return next(iter(by_body))
            # DP-8943. In pieces by role: the file it was cut from is closed.
            whole = f'surface_{body}{self.WHOLE_SUFFIX}'
            if by_body and whole in registered:
                return whole
        by_surface_name = self._registered_surface_names()
        candidates = set()
        for element in self._elements('geometry').values():
            if self._item_value(element, 'gType') != 'surface':
                continue
            volume = self._item_value(element, 'volume')
            if volume is None or str(volume) != str(geometry_id):
                continue
            child = str(self._item_value(element, 'name', '')).strip().casefold()
            if child in by_surface_name:
                candidates.add(by_surface_name[child])
        if len(candidates) == 1:
            return next(iter(candidates))
        return None

    def _refinement_region_rows(self, *, warn: bool = True):
        """Every volume refinement, resolved onto the ``geometry{}`` key it needs.

        Split out of ``_refinement_regions`` because ``surfaceFeaturesDict``
        has to know the same answer: a span region reads a closeness field that
        only ``surfaceFeatures`` can produce, and it is named after the
        ``geometry{}`` key, not after the display name the GUI shows.

        ``warn=False`` is the silent pass the feature dictionary takes, so an
        unresolved or duplicated region is reported once -- by the writer that
        actually drops it -- instead of twice.
        """
        result: list[tuple[str, str, object]] = []
        seen: set[str] = set()
        # R139. The keys of this block are looked up in ``geometry{}``;
        # anything else is silently discarded by the mesher.
        registered = set(self._geometry_dictionary())
        for geometry_id, geometry in self._elements('geometry').items():
            if self._item_value(geometry, 'gType') != 'volume':
                continue
            group_id = self._item_value(geometry, 'castellationGroup')
            refinement = self._collection_item(
                'castellation/refinementVolumes', group_id)
            if refinement is None:
                continue
            # Plan 31. A plane, disk or plate encloses nothing, so it cannot
            # answer "is this cell inside me?". MEASURED on OpenFOAM 13,
            # ``refinementRegions.C:54-70,110-125``: the four volume-type
            # modes warn "Shell .. is not closed so testing for 'inside' may
            # fail" and then refine whatever the uninitialised volume test
            # happens to say. ``mode distance`` asks nothing of the kind --
            # ``refinementRegions.C:145-190`` only ever measures distance to
            # the surface -- so a distance ramp on an open surface is exactly
            # as valid as one on a box and stays here. The other four go to
            # ``_open_primitive_refinement_surfaces`` instead.
            if (self._item_value(geometry, 'shape') in self._OPEN_PRIMITIVE_SHAPES
                    and self._enum_value(self._item_value(
                        refinement, 'mode', 'inside')) in self._VOLUME_TYPE_MODES):
                continue
            name = str(self._item_value(
                geometry, 'name', f'volume_{geometry_id}'))
            # R139. MEASURED on annulus.stl: the GUI accepted a group
            # `core_ref` (mode inside, level 1) on the volume `annulus`, the
            # dict got `refinementRegions { annulus { ... } }` while
            # `geometry{}` held `surface_0ff6ff63...`, and snappyHexMesh
            # answered "Not all entries in refinementRegions dictionary were
            # used ... 1(annulus)" -- in the log only. The GUI called the
            # stage a clean pass and marked Castellation done.
            key = self._registered_volume_name(
                geometry_id, name, registered, volume=geometry)
            if key is None:
                if warn:
                    self.warn(
                        'refinement.region.unresolved',
                        f'volume refinement on {name} was not written: nothing '
                        f'in the geometry block of snappyHexMeshDict '
                        f'corresponds to that volume, and snappyHexMesh '
                        f'discards refinement regions it cannot match',
                        field_id='castellation/refinementVolumes',
                        requested=name, severity='error')
                continue
            if key in seen:
                if warn:
                    self.warn(
                        'refinement.region.duplicate',
                        f'volume refinement on {name} was not written: '
                        f'{key} already carries one, and a dictionary holds '
                        f'one refinement region per geometry entry',
                        field_id='castellation/refinementVolumes',
                        requested=name, applied=key, severity='error')
                continue
            seen.add(key)
            result.append((key, name, refinement))
        return result

    #: The two modes ``refinementRegions.C`` sizes from a surface's local span
    #: rather than from a distance ramp.
    _SPAN_MODES = ('insideSpan', 'outsideSpan')

    def _volume_band_ramp(self, refinement, name: str,
                          mode: str) -> list[tuple[float, int]]:
        """DP-586: the ``castellation/volumeBands`` rows of one volume group.

        Field audit 0924 snappy-front D13. The ramp a workflow page can
        author: rows named by the group, in increasing distance, read only in
        ``distance`` mode. In any other mode Foundation 13 takes one level, so
        the rows are left out and said to be, rather than the first one
        standing in for the group's own level.
        """
        group = str(self._item_value(refinement, 'groupName', '') or '')
        if not group.strip():
            return []
        rows = sorted(
            (float(self._item_value(band, 'distance', 0.0)),
             int(self._item_value(band, 'level', 0)))
            for band in self._elements('castellation/volumeBands').values()
            if str(self._item_value(band, 'groupName', '')) == group)
        if rows and mode != 'distance':
            self.warn(
                'refinement.volume_bands.unused',
                f'volume refinement {name} is in {mode} mode, so the '
                f'{count_text(len(rows), "distance band")} it holds will not '
                f'be written; switch the group to distance mode to use them',
                field_id='meshing.castellation.volume_bands')
            return []
        return self._with_own_step(rows, refinement, name)

    def _with_own_step(self, rows, refinement, name: str):
        """*rows* with the distance and level of the group itself.

        DP-9383. They stand in the same editor as the bands, and were dropped
        without a word as soon as there was one. The pair a new group starts
        with, in the form (`start_distance`) or without one, is nobody's
        request; one that cannot stand among the bands is left out, and that
        is said.
        """
        own = (float(self._item_value(refinement, 'distance', 1.0)),
               int(self._item_value(refinement, 'volumeRefinementLevel', 1)))
        start = volume_bands.start_distance(
            None if self.bbox is None else self._bbox_tuple(self.bbox))
        if not rows or own in rows or own[1] == 1 and any(
                math.isclose(own[0], given, rel_tol=1e-6)
                for given in (1.0, start)):
            return rows
        ramp = sorted([*rows, own])
        if all(near[0] < far[0] and near[1] >= far[1]
               for near, far in zip(ramp, ramp[1:])):
            return ramp
        self.warn(
            'refinement.volume_bands.own_step_unused',
            f'volume refinement {name}: its own step (level {own[1]} within '
            f'{own[0]:g} m) does not fit its distance bands, which must refine '
            'less the further they reach, so only the bands are written',
            field_id='meshing.castellation.volume_bands')
        return rows

    def _refinement_bands(self, refinement, name: str, mode: str) -> list[list]:
        """The ordered ``(distance level)`` pairs of one refinement region.

        C31-08. ``refinementRegions.C:145-190`` reads ``mode distance`` as a
        ``List<Tuple2<scalar, label>>`` and refines each band in turn, so one
        region can hold a wake at level 3 within 5 mm and level 1 within 50 mm.
        This writer only ever emitted ``levels ((distance level))`` -- one
        band -- so the ramp OpenFOAM's own tutorials use was unreachable from
        the GUI. The rows come from the ``bands`` list; a project saved before
        that list existed has none, and its single ``distance`` /
        ``volumeRefinementLevel`` pair is band one.

        The two ordering rules are Foundation 13's, not this program's: it
        raises ``FatalError`` -- "Refinement should be specified in order of
        increasing distance (and decreasing refinement level)" -- and a
        FatalError inside snappyHexMesh is a failed stage with the reason in a
        log, so the same rule is enforced here where the user can still fix it.
        """
        # DP-2210. ``castellation/volumeBands`` is the one store the guided
        # editor shows and edits, so it is read first; the nested ``bands`` of
        # a project that was never migrated (a volume with no group name) only
        # stands in for a group with no live rows.
        rows: list[tuple[float, int]] = self._volume_band_ramp(
            refinement, name, mode)
        if not rows:
            try:
                elements = refinement.elements('bands')
            except Exception:
                elements = {}

            def order(item):
                # ``IntKeyList`` hands back stringified integers, and "10"
                # sorts before "2" as text -- which would silently reorder a
                # ramp.
                try:
                    return (0, int(str(item)), '')
                except (TypeError, ValueError):
                    return (1, 0, str(item))

            for key in sorted(elements, key=order):
                band = elements[key]
                rows.append((float(self._item_value(band, 'distance', 0.0)),
                             int(self._item_value(band, 'level', 0))))
        if not rows:
            rows = [(float(self._item_value(refinement, 'distance', 1.0)),
                     int(self._item_value(
                         refinement, 'volumeRefinementLevel', 1)))]
        if mode in self._SPAN_MODES and len(rows) > 1:
            raise ValueError(
                f'volume refinement {name} is in {mode} mode with '
                f'{len(rows)} refinement bands; Foundation 13 reads a single '
                f'"level (distance level)" pair for that mode and cannot use '
                f'a ramp — use mode distance, or keep one band')
        for index, (distance, level) in enumerate(rows):
            if not math.isfinite(distance) or distance <= 0:
                raise ValueError(
                    f'volume refinement distance for {name} must be positive '
                    f'(band {index + 1} asks for {distance})')
            if level < 0:
                raise ValueError(
                    f'volume refinement level for {name} must not be negative '
                    f'(band {index + 1} asks for {level})')
            if index == 0:
                continue
            previous_distance, previous_level = rows[index - 1]
            if distance <= previous_distance or level > previous_level:
                raise ValueError(
                    f'volume refinement bands for {name} must be given in '
                    f'order of increasing distance and non-increasing level; '
                    f'band {index} is ({previous_distance} {previous_level}) '
                    f'and band {index + 1} is ({distance} {level}). '
                    f'Foundation 13 stops the mesher on this exact condition')
        return [[distance, level] for distance, level in rows]

    def _warn_of_volumes_outside(self) -> None:
        """Name each refinement volume that lies outside the background box.

        DP-7545. Such a volume refines nothing, and nothing said so: a box
        left behind by a move of the geometry gave 16,668 cells for 27,672.
        """
        from foammesh.core.geometry import tied
        from foammesh.core.mesh.domain_box import domain_box

        read = getattr(self.db, 'data', None)
        if self.bbox is None or not callable(read):
            return
        box = domain_box(self.db, geometry_bounds=self._bbox_tuple(self.bbox))
        for name in () if box is None else tied.outside(
                read(), box.bounds[0::2], box.bounds[1::2], route='snappy'):
            self.warn(
                'refinement.region.outside',
                f'{name} refines nothing: it lies outside the background '
                'mesh. Move it, or set its size and position again',
                field_id='castellation/refinementVolumes', requested=name)

    def _warn_of_bands_without_group(self, groups: str) -> None:
        """Name the bands that name no group of *groups*: they refine nothing,
        and a band of a group with another name was dropped without a word."""
        path = volume_bands.BANDS_OF[groups]
        names = {str(self._item_value(row, 'groupName', ''))
                 for row in self._elements(groups).values()}
        lost = list(dict.fromkeys(
            str(self._item_value(band, 'groupName', ''))
            for band in self._elements(path).values()))
        lost = [name for name in lost if name not in names]
        if not lost:
            return
        kind = ('distance' if path == volume_bands.PATH else 'feature')
        named = ', '.join(f'"{name}"' for name in lost if name.strip())
        self.warn(
            'refinement.bands.no_group',
            f'the {kind} bands of {named} refine nothing: there is no such '
            'refinement group. Give them the name of a group, or remove them'
            if named else f'{kind} bands without a group refine nothing. Give '
            'them the name of a group, or remove them',
            field_id=path, requested=lost, applied='(not written)')

    def _refinement_regions(self) -> dict:
        result: dict[str, dict] = {}
        self._warn_of_bands_without_group('castellation/refinementVolumes')
        self._warn_of_volumes_outside()
        surface_names = {surface['name'] for surface in self.surfaces}
        surface_names.update(self._whole_files())
        for key, name, refinement in self._refinement_region_rows():
            mode = str(self._item_value(refinement, 'mode', 'inside'))
            entry: dict[str, object] = {'mode': mode}
            bands = self._refinement_bands(refinement, name, mode)
            if mode == 'distance':
                entry['levels'] = bands
            elif mode in self._SPAN_MODES:
                # C31-08. Two prerequisites, both of which OpenFOAM 13 turns
                # into a FatalError once the mesher is already running, and
                # both of which are decidable here.
                if key not in surface_names:
                    raise ValueError(
                        f'volume refinement {name} asks for {mode}, which '
                        f'Foundation 13 measures across a triangulated '
                        f'surface; {key} is a searchable primitive (a box, '
                        f'sphere or cylinder) and the mesher refuses it with '
                        f'"is not a triSurface as required by refinement '
                        f'modes insideSpan and outsideSpan". Draw the region '
                        f'as geometry, or use inside/outside/distance')
                cells = int(self._item_value(refinement, 'cellsAcrossSpan', 5))
                if cells < 1:
                    raise ValueError(
                        f'volume refinement {name} asks for {cells} cells '
                        f'across the span; Foundation 13 divides by that '
                        f'count, so it has to be at least one')
                # ``level`` is a single Tuple2 here, not a label: see
                # ``setAndCheckLevels`` in refinementRegions.C, which reads
                # ``Tuple2<scalar, label> distLevel(dict.lookup("level"))``
                # for these two modes only.
                entry['level'] = bands[0]
                entry['cellsAcrossSpan'] = cells
            else:
                # Foundation 13's native spelling for inside/outside.
                entry['level'] = bands[0][1]
            gap = self._item_element(refinement, 'gapRefinement')
            gap_direction = str(self._item_value(gap, 'direction', 'none'))
            increment = self._item_element(refinement, 'levelIncrement')
            increment_disabled = bool(
                self._item_value(increment, 'disabled', True))
            if gap_direction != 'none' or not increment_disabled:
                raise ValueError(
                    f'volume refinement {name} uses unsupported gap/anisotropic '
                    'controls; Foundation 13 supports inside, outside, distance, '
                    'insideSpan, outsideSpan, level/levels, and cellsAcrossSpan '
                    'only')
            result[key] = entry
        return result

    def _span_closeness_surfaces(self) -> dict[str, str]:
        """``geometry{}`` key -> the span mode that needs its closeness field.

        C31-08. ``refinementRegions.C:576-604`` opens
        ``<surface>.closeness.internalPointCloseness`` (or ``external`` for
        ``outsideSpan``) with ``IOobject::MUST_READ`` while it is *reading the
        dictionary*, so a span region without that file does not mesh badly --
        snappyHexMesh dies before it starts. Only ``surfaceFeatures`` writes
        it, and only when its dictionary carries a ``closeness`` sub-dictionary
        with ``pointCloseness on`` (``surfaceFeatures.C:439-540``). This is the
        list ``surfaceFeaturesDict`` has to switch that on for.
        """
        wanted: dict[str, str] = {}
        surface_names = {surface['name'] for surface in self.surfaces}
        surface_names.update(self._whole_files())
        for key, _name, refinement in self._refinement_region_rows(warn=False):
            mode = str(self._item_value(refinement, 'mode', 'inside'))
            if mode in self._SPAN_MODES and key in surface_names:
                wanted[key] = mode
        return wanted

    def _cell_limits(self) -> tuple[int, int]:
        """``(maxLocalCells, maxGlobalCells)`` as written for this run.

        Plan 50 IP3 (DP-6231): no fixed cell cap. The schema default of
        ``castellation/maxGlobalCells`` is :data:`SAFE_MAX_CELLS`
        (2,000,000,000), and that stored value means "from memory": the
        writer replaces it with the cells the free memory holds by the RAM
        gate's own reading and per-cell figure
        (``resource_budget.mesher_cell_capacity('snappy')``), or writes
        2,000,000,000 itself when the machine gives no memory figure. Any
        other stored value is the user's and is written as typed. A
        configuration does not record who wrote a value (the schema default
        is written into it, and sizing proposals use the same paths), so the
        default is the one value that cannot be told from a typed one; it is
        the 32-bit-label ceiling, so reading it as "from memory" never lowers
        what the user asked for below a count OpenFOAM could hold.

        ``maxLocalCells`` keeps its 10,000,000 default: in OpenFOAM
        Foundation 13 it only decides when a parallel run rebalances,
        ``snappyRefineDriver.C:148``
        ``(mesh.nCells() >= refineParams.maxLocalCells()),`` inside the
        ``returnReduce(..., orOp<bool>())`` that calls
        ``meshRefiner_.balanceAndRefine``; it never stops refinement. When a
        memory-derived global limit falls to or below it, it is written as
        half the global one, so a parallel run keeps local below global.
        """
        from foammesh.support.resource_budget import (
            SAFE_MAX_CELLS, mesher_cell_capacity)

        local = self._int('castellation/maxLocalCells', 10000000)
        stored = self._int('castellation/maxGlobalCells', SAFE_MAX_CELLS)
        if stored != SAFE_MAX_CELLS:
            self.cell_limit_source = 'user'
            return local, stored
        # Read once per builder: free memory moves between two reads, and a
        # case whose dictionary is written twice (or read back for the run's
        # report) must say one limit, not two a few hundred cells apart.
        if not hasattr(self, '_memory_cell_capacity'):
            self._memory_cell_capacity = mesher_cell_capacity('snappy')
        capacity = self._memory_cell_capacity
        if capacity is None:
            self.cell_limit_source = 'safe_maximum'
            total = SAFE_MAX_CELLS
        else:
            self.cell_limit_source = (
                'safe_maximum' if capacity >= SAFE_MAX_CELLS else 'memory')
            total = max(2, capacity)
        if local >= total:
            local = max(1, total // 2)
        return local, total

    def _warn_local_cells_above_global(self, castellated: dict) -> None:
        """DP-585 (field audit 0924 snappy-front D12).

        ``maxLocalCells`` is the per-processor ceiling and ``maxGlobalCells``
        the whole-mesh one, so a local limit above the global one can never
        be the limit that stops refinement. OpenFOAM 13 accepts it without a
        word; the setting is still almost certainly a typo, so it is said
        here rather than refused.
        """
        local = castellated.get('maxLocalCells')
        total = castellated.get('maxGlobalCells')
        if isinstance(local, int) and isinstance(total, int) and local > total:
            self.warn(
                'castellation.max_local_cells.above_global',
                f'Max local cells ({local}) is above Max global cells '
                f'({total}). The local limit is per processor, so it can '
                f'never stop refinement before the global one does; lower it '
                f'or raise Max global cells.',
                field_id='meshing.castellation.max_local_cells',
                requested=local, applied=local)

    def _refine_coarse_farfield(self, d: dict) -> None:
        """Bring a coarsened far field back to the target around the bodies.

        Plan 37 #7. When `farfield_plan` meshed the block at ``2^k`` times the
        target, a ``searchableBox`` around the bodies is refined ``inside`` to
        level ``k`` -- exactly the target -- and every level the user set is
        raised by ``k``, so each physical size on the bodies is the one asked
        for. The farfield surface keeps level 0: it is cut by coarse cells.
        """
        plan = self._farfield_coarsening()
        if plan is None:
            return
        from foammesh.core.mesh import snappy_farfield

        k = int(plan['level'])
        castellated = d['castellatedMeshControls']
        for name, entry in castellated['refinementSurfaces'].items():
            if name == snappy_farfield.GEOMETRY_KEY:
                continue
            self._raise_surface_level(entry, k)
        for entry in castellated['features']:
            if entry['file'] == f'"{snappy_farfield.EDGES_FILE}"':
                continue                    # DP-8949: at the domain's level
            if 'levels' in entry:
                entry['levels'] = [[distance, int(level) + k]
                                   for distance, level in entry['levels']]
            elif 'level' in entry:
                entry['level'] = int(entry['level']) + k
        for entry in castellated['refinementRegions'].values():
            if 'levels' in entry:
                entry['levels'] = [[distance, int(level) + k]
                                   for distance, level in entry['levels']]
            elif isinstance(entry.get('level'), (list, tuple)):
                distance, level = entry['level']
                entry['level'] = [distance, int(level) + k]
            elif 'level' in entry:
                entry['level'] = int(entry['level']) + k
        zoned = self._fine_zone() is not None
        stem = key = self.FINE_ZONE_KEY if zoned else self.NEAR_BODY_KEY
        taken = set(d['geometry']) | set(castellated['refinementRegions'])
        suffix = 1
        while key in taken:
            key = f'{stem}_{suffix}'
            suffix += 1
        near = plan['near']
        d['geometry'][key] = {
            'type': 'searchableBox',
            'min': [near[0], near[2], near[4]],
            'max': [near[1], near[3], near[5]]}
        castellated['refinementRegions'][key] = {'mode': 'inside', 'level': k}
        self.warn(
            'base_grid.fine_zone.coarsened' if zoned
            else 'base_grid.farfield.coarsened',
            f'{"the base grid outside the fine zone" if zoned else "the far field"} is meshed at {plan["cell"]:.4g} m cells (2^{k} x '
            f'the {plan["target"]:g} m target) and refined back to '
            f'{plan["target"]:g} m inside a box {self._extent_text(near)}'
            f'{"" if zoned else " around the bodies"}; every refinement level is written {k} '
            f'higher so the sizes on the bodies are the ones set. Filling '
            f'{"the block" if zoned else "the far field"} at the target would have been '
            f'{plan["uniform_cells"]:,} background cells',
            field_id='meshing.base_grid.target_cell_size',
            requested=plan['target'], applied=plan['cell'], severity='info')

    @staticmethod
    def _raise_surface_level(entry: dict, k: int) -> None:
        level = entry.get('level')
        if isinstance(level, (list, tuple)) and len(level) == 2:
            entry['level'] = [int(level[0]) + k, int(level[1]) + k]
        for region in (entry.get('regions') or {}).values():
            if isinstance(region, dict):
                CaseBuilder._raise_surface_level(region, k)

    @staticmethod
    def _extent_text(bounds) -> str:
        # DP-165: one triple, one unit, one precision -- the shared writer.
        from foammesh.core.mesh.presentation import extent_text

        return extent_text([bounds[2 * axis + 1] - bounds[2 * axis]
                            for axis in range(3)])

    def snappy_hex_mesh_dict(self, *, castellation=True, snap=True, layers=True) -> str:
        if self.surfaces:
            self._refuse_surface_scale()
        local_cells, global_cells = self._cell_limits()
        castellated = {
            'maxLocalCells': local_cells,
            'maxGlobalCells': global_cells,
            'minRefinementCells': self._int('castellation/minRefinementCells', 0),
            'maxLoadUnbalance': self._v('castellation/maxLoadUnbalance', 0.5),
            'nCellsBetweenLevels':
                self._int('castellation/nCellsBetweenLevels', 3),
            'features': (self._feature_files()
                         + self._farfield_feature_files()),
            'refinementSurfaces': self._refinement_surfaces(),
            'resolveFeatureAngle': self._v('castellation/resolveFeatureAngle', '30'),
            'refinementRegions': self._refinement_regions(),
            'allowFreeStandingZoneFaces': self._v(
                'castellation/allowFreeStandingZoneFaces', True),
        }
        for refusal in sorted(self._zone_refusals,          # DP-8086
                              key=lambda item: item.on_refinement):
            raise refusal
        self._warn_local_cells_above_global(castellated)  # DP-585
        self._interfaces_without_free_standing_faces(castellated)  # DP-6682
        # F-06. One seed is written singular, several are written as the
        # ``List<point>`` v13 reads; nothing is dropped and nothing is warned
        # about, because Foundation 13 keeps every region the list names.
        seeds = self._seeds_off_faces(self._fluid_seeds())
        # F-18. ``refinementParameters.C`` reads ``insidePoints`` first, then
        # ``insidePoint``, then ``locationInMesh`` -- the last is the
        # backwards-compatible fallback the annotated dictionary no longer
        # spells. Both keys written here are the release's own names, so a
        # dictionary FoamMesh produces can be read against OpenFOAM 13's own
        # documentation instead of only against its compatibility table.
        if len(seeds) > 1:
            castellated['insidePoints'] = [list(point) for point in seeds]
        elif seeds:
            castellated['insidePoint'] = list(seeds[0])
        # Plan 37 UF16. Every space holding one is removed. Written only when
        # there is one and no region point (DP-7983), so a project without
        # them writes today's bytes.
        excludes = self._exclude_points()
        if excludes:
            self._refuse_void_exclusions(excludes, seeds)
            if not self._seeds_leave_them_out(castellated, excludes, seeds):
                castellated['outsidePoints'] = [
                    list(point) for _name, point in excludes]
        # Plan 37 UF14. A seed outside the farfield would keep the ring the
        # block adds around it, and an authored block that does not hold the
        # farfield cannot be cut by it: both are refused before writing.
        farfield = self._farfield()
        if farfield is not None:
            names = self._seed_names()
            self._farfield_checks(farfield, (
                [(name, 'fluid', seed) for name, seed in zip(names, seeds)]
                if len(names) == len(seeds) else seeds), excludes)
        self._add_optional(castellated, 'castellation', (
            'gapLevelIncrement', 'planarAngle'))
        self._add_toggles(castellated, 'castellation', (
            'useTopologicalSnapDetection', 'handleSnapProblems',
            # C31-08. The companion switch to the span modes: it decides
            # whether the refinement a span asks for may reach past the span.
            'extendedRefinementSpan'))
        # DP-5712. Feature snapping is one choice, written as the two
        # snapControls switches with at most one of them true.
        from foammesh.db.configurations_schema import (
            featureSnapSwitches, isMultiRegionCase)
        implicit, explicit = featureSnapSwitches(
            self._v('snap/featureSnapping', 'explicit'))
        # Read by the explicit snapper where regions or zones meet, and
        # nowhere else; the page hides it everywhere else, so a value left
        # stored from another setup is not written behind the user's back.
        multi_region = bool(self._v('snap/multiRegionFeatureSnap', False))
        applies = explicit and isMultiRegionCase(self.db)
        if multi_region and not applies:
            self.warn(
                'snap.multi_region.inapplicable',
                'Multi-region feature snapping was written off: it is read '
                'by explicit feature snapping on a case with more than one '
                'region or zone, and this setup is not one.',
                field_id='meshing.snap.multi_region_feature_snap',
                requested=True, applied=False, severity='info')
        snap_controls = {
            # DP-6076: the schema default, see configurations_schema.
            'nSmoothPatch': self._v('snap/nSmoothPatch', '3'),
            'tolerance': self._v('snap/tolerance', '3'),
            'nSolveIter': self._v('snap/nSolveIter', '30'),
            'nRelaxIter': self._v('snap/nRelaxIter', '5'),
            'implicitFeatureSnap': implicit,
            'explicitFeatureSnap': explicit,
            'nFeatureSnapIter': self._v('snap/nFeatureSnapIter', '15'),
            'multiRegionFeatureSnap': multi_region and applies,
        }
        # C31-11. ``snapParameters.C:44-46`` reads this with
        # ``lookupOrDefault(..., true)``, so DEFAULT must leave it out rather
        # than write ``true``: an existing case has to produce the dictionary
        # it always did.
        self._add_toggles(snap_controls, 'snap', ('detectNearSurfacesSnap',))
        layer_surfaces = self._layer_surfaces()
        self._layers_in_one_unit(layer_surfaces, castellated)
        if layers and not layer_surfaces:
            # DP-112. MEASURED on all nine meshed snappy legs of the 1f2787eb
            # sweep: castellation, snap and layers reported the same cell
            # count, and the log said `No layers to generate ...`. The stage
            # ran, exited 0, and was ticked. The dictionary explains it --
            # `layers { }` is empty, so there is no patch for addLayers to
            # grow on. v13 treats that as a request for nothing rather than as
            # an error, which is correct of it; what was missing is anyone
            # saying so while the user is still looking at the case.
            self.warn(
                'layers.no_patch_selected',
                'the layers stage is enabled but no patch is configured to '
                'grow layers, so snappyHexMesh will report success without '
                'changing the mesh; assign a layer group to at least one '
                'surface, or turn the layers stage off',
                field_id='addLayers/layers',
                requested='add layers', applied='(no patch selected)')
        # A frozen patch is `nSurfaceLayers 0` and nothing else, so it carries
        # no thickness to read a global default from and none to disagree
        # about. Taking the defaults from the first entry regardless would
        # raise KeyError the moment a frozen group happened to sort first.
        growing = {name: values for name, values in layer_surfaces.items()
                   if 'firstLayerThickness' in values}
        if growing:
            first_name, first_layer = next(iter(growing.items()))
            default_first = first_layer['firstLayerThickness']
            default_ratio = first_layer['expansionRatio']
            default_minimum = first_layer['minThickness']
            # v13 takes the three thicknesses globally and lets a patch entry
            # override them. Whichever group happens to be first therefore sets
            # the dictionary-wide default for every patch that does not carry
            # its own -- so groups that disagree do not merge, one of them
            # simply wins. Silently, until WP2.2.
            for key, label in (('firstLayerThickness', 'first layer thickness'),
                               ('expansionRatio', 'expansion ratio'),
                               ('minThickness', 'minimum thickness')):
                disagreeing = sorted(
                    name for name, values in growing.items()
                    if values.get(key) != first_layer[key])
                if not disagreeing:
                    continue
                # DP-8886. By group: both sides of a baffle are one, and the
                # key of a pattern brings quotes of its own.
                named = {name: self._layer_group_names.get(name)
                         or str(name).strip('"') for name in growing}
                kept, what = named[first_name], 'layer groups'
                others = sorted({named[name] for name in disagreeing} - {kept})
                if not others:
                    kept, what = str(first_name).strip('"'), 'patches'
                    others = [str(name).strip('"') for name in disagreeing]
                self.warn(
                    f'layer_global_{key}_substituted',
                    f'{len(others) + 1} {what} request different '
                    f'{label} values; snappyHexMeshDict carries one global '
                    f'default, so the value from "{kept}" was written '
                    f'for the dictionary and {", ".join(others)} '
                    f'{"differ" if len(others) > 1 else "differs"}',
                    field_id=f'addLayers/layers/{key}',
                    requested=sorted({
                        str(values.get(key)) for values in growing.values()}),
                    applied=first_layer[key])
        else:
            default_first = 0.25
            default_ratio = 1.2
            default_minimum = 0.1
        add_layers = {
            'layers': self._with_farfield_layer_entry(
                self._with_free_sheet_layer_entries(
                    self._with_baffle_layer_entries(
                        self._with_shared_face_layers_said(
                            layer_surfaces,
                            castellated.get('refinementSurfaces') or {}),
                        castellated.get('refinementSurfaces') or {}),
                    castellated.get('refinementSurfaces') or {})),
            'relativeSizes': getattr(
                self, '_layer_relative_sizes', True),
            # v13 determines the layer specification from the two global
            # thickness keys. Per-patch values override the same pair.
            'firstLayerThickness': default_first,
            'expansionRatio': default_ratio,
            'minThickness': default_minimum,
            'featureAngle': self._required('addLayers/featureAngle'),
            'slipFeatureAngle': self._required('addLayers/slipFeatureAngle'),
            'nGrow': self._required('addLayers/nGrow'),
            'nRelaxIter': self._required('addLayers/nRelaxIter'),
            'maxFaceThicknessRatio':
                self._required('addLayers/maxFaceThicknessRatio'),
            'nSmoothSurfaceNormals':
                self._required('addLayers/nSmoothSurfaceNormals'),
            'nSmoothThickness': self._required('addLayers/nSmoothThickness'),
            # F-18. Both the schema path and the written key are OpenFOAM 13's
            # own spelling now; the misspelt path is renamed on load by
            # ``migrateDocument``, so there is nothing left to fall back to.
            'minMedialAxisAngle': self._required('addLayers/minMedialAxisAngle'),
            'maxThicknessToMedialRatio':
                self._required('addLayers/maxThicknessToMedialRatio'),
            'nSmoothNormals': self._required('addLayers/nSmoothNormals'),
            'nBufferCellsNoExtrude':
                self._required('addLayers/nBufferCellsNoExtrude'),
            'nLayerIter': self._required('addLayers/nLayerIter'),
            'nRelaxedIter': self._required('addLayers/nRelaxedIter'),
            'meshShrinker': self._required('addLayers/meshShrinker'),
        }
        self._name_minimum_above_stack(
            add_layers['layers'], add_layers['relativeSizes'])
        # Plan 37 UF15: concaveAngle and mergeFaces join the optional keys.
        # DP-8160: mergeFaces is off by default, so false is written.
        self._add_optional(add_layers, 'addLayers', (
            'nMedialAxisIter', 'nSmoothDisplacement', 'concaveAngle'))
        self._add_toggles(add_layers, 'addLayers', (
            'detectExtrusionIsland', 'additionalReporting', 'mergeFaces'))
        quality = self._quality_controls()
        d = {
            'castellatedMesh': castellation,
            'snap': snap,
            'addLayers': layers,
            # v13 requires a name-keyed entry with an explicit quoted ``file``;
            # the filename-as-key form is rejected ("keyword file is undefined").
            'geometry': self._geometry_dictionary(),
            'castellatedMeshControls': castellated,
            'snapControls': snap_controls,
            'addLayersControls': add_layers,
            'meshQualityControls': quality,
            'mergeTolerance': self._v('meshQuality/mergeTolerance', '1e-6'),
        }
        self._refine_coarse_farfield(d)
        self._name_zone_parts(d)
        if layers:
            self._warn_first_layer_stack(d)
        d.update(self._advanced_options())
        # DP-8068. OpenFOAM leaves a symmetry face out of the snapping.
        from foammesh.openfoam.snapped_patch_types import (
            dictionary_as_patch, said_by_hand)
        dictionary_as_patch(castellated['refinementSurfaces'])
        return said_by_hand(format_dictionary_file('snappyHexMeshDict', d))

    def _advanced_options(self) -> dict:
        """The top-level snappyHexMeshDict switches the user turned on."""
        found: dict = {}
        # C31-11. ``snappyHexMesh.C:715`` reads ``keepPatches`` off the top
        # level; with it on, a patch that ended the run with no faces survives
        # into ``constant/polyMesh/boundary`` instead of being deleted at
        # ``:1168``, ``:1214`` and ``:1271``.
        self._add_toggles(found, 'snappyAdvanced', ('keepPatches',))
        # Diagnostics are lists of words and there is no "none" spelling, so a
        # case with no flag on must not carry the keyword at all.
        for key, flags in (('writeFlags', WRITE_FLAGS),
                           ('debugFlags', DEBUG_FLAGS)):
            chosen = [flag for flag in flags
                      if self._bool(f'snappyAdvanced/{key}/{flag}')]
            if chosen:
                found[key] = chosen
        return found

    def _bool(self, path) -> bool:
        value = self._v(path, False)
        if isinstance(value, str):
            return value.strip().lower() in ('true', 'yes', 'on', '1')
        return bool(value)

    def _add_optional(self, target: dict, prefix: str, keys) -> None:
        """Write each of *keys* only if the project actually set it.

        These are controls OpenFOAM already has a default for. Writing our own
        value into every case would change meshes that were tuned before the
        control existed, so an unset control leaves the dictionary alone.
        """
        for key in keys:
            value = self._v(f'{prefix}/{key}')
            if value is not None and str(value).strip() != '':
                target[key] = value

    def _add_toggles(self, target: dict, prefix: str, keys) -> None:
        """The same, for the three-state switches.

        ``BoolType`` cannot say "no opinion", so these are enums whose DEFAULT
        member means the key is not written.
        """
        for key in keys:
            value = self._enum_value(self._v(f'{prefix}/{key}', 'default'))
            if value in ('on', 'off'):
                target[key] = value == 'on'

    def decompose_par_dict(self, n: int | None = None,
                           method: str | None = None) -> str:
        """Plan 26 WP9.2. The method is a configured field, not a constant.

        Snappy's refinement is decomposition-sensitive, so this is a meshing
        input: `duct` moves +12.4% in cell count between serial and 16 ranks
        while a 609k-cell `annulus` moves -0.04% on the same ranks. The
        coefficients `hierarchical` and `simple` require are written by the
        same builder, because a dictionary naming one of them without its `n`
        vector is one `decomposePar` rejects.
        """
        from foammesh.openfoam.decomposition import (
            DecompositionError, DecompositionSettings, build,
        )

        if n is None:
            # Plan 31 CP-07 item 6. This used to fall back to
            # ``mesh/execution/maxCpuCores``, which is a *ceiling*, not a rank
            # count: a project whose limit was 8 and whose Parallel
            # Environment said 4 got ``numberOfSubdomains 8`` written into the
            # case while the launcher started ``mpirun -np 4``. The dictionary
            # and the run then disagreed about the one number they both name,
            # which is exactly what V16a exists to catch. Nothing knows the
            # effective ranks at generation time, so the answer is the honest
            # one -- serial -- and the rank count is written by the engine
            # seam at launch, from the allocation that actually ran.
            n = int(self.requested_ranks or 1)
            serial_placeholder = not self.requested_ranks
        else:
            serial_placeholder = False
        settings = DecompositionSettings.read(self.db)
        if serial_placeholder and settings.cells:
            # DP-7087. Generation writes the serial stand-in above, and the
            # cell split a user typed for hierarchical or simple (2 2 1 for
            # four cores) does not make one subdomain, so building it raised
            # "makes 4 subdomains but the run uses 1": Generate grid failed
            # before any run, on a split that was right for the run. The
            # stand-in is written with the even split of one rank; the split
            # as typed is written, and checked against the ranks, at launch.
            from foammesh.openfoam.decomposition import parse_cells
            try:
                parse_cells(settings.cells, n)
            except DecompositionError:
                settings = _replace_dataclass(settings, cells='')
        if method is not None:
            # `replace`, not a positional rebuild: the constraint and weight
            # settings are further down the field list and a positional call
            # silently dropped every one of them when a method was overridden.
            settings = _replace_dataclass(
                settings,
                method=str(getattr(method, 'value', method)).split('.')[-1])
        zones = self.face_zone_names()
        if settings.preserve_face_zones and not zones:
            self.warn(
                'decompose.preserve_face_zones.no_zones',
                'the decomposition was asked to keep faceZones whole and this '
                'case creates none, so no constraint is written',
                field_id='mesh/execution/preserveFaceZones',
                requested='preserveFaceZones', applied='none',
                severity='info')
        elif zones and not settings.preserve_face_zones and int(n) > 1:
            # The user cannot know to ask: the zones are created by the
            # castellation step from `cfdType`, not typed in anywhere, and a
            # zone cut across processors fails in the solver rather than here.
            self.warn(
                'decompose.preserve_face_zones.available',
                f'this case creates {count_text(len(zones), "faceZone")} '
                f'({", ".join(zones)}) and the decomposition may cut them '
                f'across processors; "Keep faceZones whole" on the Execution '
                f'page writes the preserveFaceZones constraint that stops it',
                field_id='mesh/execution/preserveFaceZones',
                requested='none', applied='none', severity='info')
        try:
            document = build(
                int(n), method=settings.method, order=settings.order,
                cells=settings.cells,
                constraints=settings.constraints(zones),
                weight_field=settings.weight_field)
        except DecompositionError as error:
            raise ValueError(str(error)) from error
        return format_dictionary_file('decomposeParDict', document)

    def face_zone_names(self) -> tuple[str, ...]:
        """Every faceZone ``castellatedMeshControls`` asks snappy to create.

        Plan 31 (parallel.decompose_extras). ``preserveFaceZones`` needs the
        names, and the *product* is the only party that knows them --
        ``_refinement_surfaces`` derives them from each group's ``cfdType``
        (``none`` and ``cellZone`` make an internal zone, ``interface`` makes
        a baffle or boundary one). Asking the user to type them would be
        asking them to guess.
        """
        names: list[str] = []
        try:
            surfaces = self._refinement_surfaces()
        except Exception:                                    # noqa: BLE001
            return ()
        for entry in surfaces.values():
            regions = entry.get('regions') if isinstance(entry, dict) else None
            for candidate in ([entry] + list((regions or {}).values())
                              if isinstance(regions, dict) else [entry]):
                if not isinstance(candidate, dict):
                    continue
                zone = candidate.get('faceZone')
                if zone and str(zone) not in names:
                    names.append(str(zone))
        return tuple(names)

    def control_dict(self) -> str:
        """Minimal utility case control required by all OpenFOAM executables.

        Plan 50 IP15 (DP-6420). The write format and precision come from the
        one setting in :mod:`foammesh.openfoam.working_format`.
        """
        from foammesh.openfoam.working_format import control_entries
        return format_dictionary_file('controlDict', {
            'application': 'snappyHexMesh',
            'startFrom': 'startTime',
            'startTime': 0,
            'stopAt': 'endTime',
            'endTime': 1,
            'deltaT': 1,
            'writeControl': 'timeStep',
            'writeInterval': 1,
            'purgeWrite': 0,
            **control_entries(),
            'timeFormat': 'general',
            'timePrecision': 6,
            'runTimeModifiable': True,
        })

    # assembly -------------------------------------------------------------
    def write_case(self, case_dir) -> dict:
        """Write the system/ dicts into *case_dir*; returns {name: path}."""
        case_dir = Path(case_dir)
        system = case_dir / 'system'
        system.mkdir(parents=True, exist_ok=True)
        written = {}
        dictionaries = {
            'blockMeshDict': self.block_mesh_dict(),
            'controlDict': self.control_dict(),
            'surfaceFeaturesDict': self.surface_features_dict(),
        }
        try:
            dictionaries['snappyHexMeshDict'] = self.snappy_hex_mesh_dict()
        except SurfaceRoleRefusal as refusal:
            # DP-8157. What it asks for is set on the Refinement page, which
            # opens after the base grid: that is written, and said to be all.
            if not refusal.on_refinement:
                raise
            self.warn('snappy.after_base_grid',
                      f'The mesh can be made up to the base grid. {refusal}',
                      field_id='castellation/refinementSurfaces',
                      requested='snappyHexMeshDict', applied='not written')
        dictionaries['decomposeParDict'] = self.decompose_par_dict()
        # Plan 31. Only when the project asked for user-defined checks. A file
        # nobody requested would change the manifest of every existing case,
        # and an unrequested file in system/ is a file someone has to explain.
        if self.wants_mesh_quality_dict():
            dictionaries['meshQualityDict'] = self.mesh_quality_dict()
        for name, text in dictionaries.items():
            p = system / name
            p.write_text(text, encoding='utf-8')
            written[name] = p
        return written

    def _exact_surfaces(self, text: str) -> str:
        """*text* with the surfaces of a model far from the origin named by
        a file OpenFOAM reads in double precision (DP-9467)."""
        return exact_points.for_openfoam(
            text, Path(self.case_dir) / 'constant' / 'triSurface',
            None if self.bbox is None else self._bbox_tuple(self.bbox))

    def write_case_staged(self, case_dir, prepared_geometry=None) -> DictionaryManifest:
        """Generate dictionaries in staging and atomically promote each file.

        The manifest is written last, so its presence means every listed file
        reached ``system`` with the recorded content digest.
        """
        case_dir = Path(case_dir)
        self.case_dir = case_dir
        surface_entries = self.stage_tri_surfaces(case_dir, prepared_geometry)
        self.write_group_manifest(case_dir, prepared_geometry)
        system = case_dir / 'system'
        system.mkdir(parents=True, exist_ok=True)
        staging = case_dir / f'.foammesh-dictionaries-{uuid4().hex}'
        try:
            generated = self.write_case(staging)
            self.stage_added_features(case_dir)
            self.stage_feature_pieces(case_dir)
            self.stage_farfield_edges(case_dir)
            staged_system = staging / 'system'
            for name in generated:
                source = staged_system / name
                text = source.read_text(encoding='utf-8')
                exact = self._exact_surfaces(text)
                if exact != text:
                    source.write_text(exact, encoding='utf-8')
            exact_points.drop_unused(
                case_dir / 'constant' / 'triSurface',
                None if self.bbox is None else self._bbox_tuple(self.bbox))
            entries = []
            for name in sorted(generated):
                source = staged_system / name
                content = source.read_bytes()
                destination = system / name
                replace_retrying(source, destination)
                entries.append({
                    'name': name,
                    'path': str(destination),
                    'sha256': hashlib.sha256(content).hexdigest(),
                    'bytes': len(content),
                })
            manifest = DictionaryManifest(
                tuple(entries), f'{self.target.flavor.value}-{self.target.version}',
                tuple(surface_entries),
                tuple(self._fluid_seed()) if self._fluid_seed() is not None else None,
                # DP-1099. The geometry extent this builder was given, not the
                # block: `load_case_context` restores it as that extent, and
                # a regeneration applies the standoff to it -- recording the
                # stood-off block made every refresh stand it off again.
                self._bbox_tuple(self.bbox),
                self._configuration_sha256(),
                {
                    _dictionary_stage(entry['name']): str(entry['sha256'])
                    for entry in entries
                },
                tuple(self.warnings), self.cell_limit_source)
            temporary = system / '.foammesh-dictionaries-manifest.tmp'
            temporary.write_text(
                json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + '\n',
                encoding='utf-8')
            replace_retrying(
                temporary, system / 'foammesh-dictionaries-manifest.json')
            return manifest
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def write_group_manifest(self, case_dir, prepared_geometry=None) -> Path:
        """Publish the case's groups, regions and interface pairs together.

        F-13. This is the writer the non-conformal reader was missing. The
        groups and regions are the prepared revision's, verbatim, so the
        ``patch_uuid`` the interface pair names resolves against the same
        record the facade validated it against; the pairs are the project's
        current ``interfacePairs`` rows. Written on every generation, so
        removing the last pair removes it from the manifest too.
        """
        prepared = (prepared_geometry if prepared_geometry is not None
                    else self.prepared_geometry)
        source = getattr(prepared, 'group_manifest', None) or {}
        reference = getattr(prepared, 'reference', None)
        document = {
            'schema_version': 2,
            'prepared_revision_id': (
                str(source.get('prepared_revision_id')
                    or getattr(reference, 'revision_id', '') or '')),
            'groups': [dict(group) for group in source.get('groups', ())],
            'regions': [dict(region) for region in source.get('regions', ())],
            'interface_pairs': self.interface_pairs(),
            # Plan 49 SR4. What the export couples after the region split.
            'couplings': self.couplings(),
            # Plan 31 CP-07 item 3. The background block's faces are published
            # alongside the prepared groups, each saying whether a person
            # named it and what they meant it to be. Without this the reader
            # met them as patches nothing declared and called them fabricated,
            # which is true but useless: it cannot tell an unnamed side of a
            # derived box from a name that was invented in place of a user's
            # inlet.
            'background_boundaries': [
                dict(item) for item in self.background_boundaries()]
            + self._farfield_boundaries(),
        }
        planes = self._sides_on_the_model()
        if planes:                                              # DP-9111
            document['sides_on_the_model'] = planes
        path = group_manifest_path(case_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix('.tmp')
        temporary.write_text(
            json.dumps(document, indent=2, sort_keys=True) + '\n',
            encoding='utf-8')
        replace_retrying(temporary, path)
        return path

    def stage_tri_surfaces(self, case_dir, prepared_geometry=None) -> list[dict]:
        """Atomically stage only immutable prepared tessellations for OpenFOAM."""
        if prepared_geometry is None:
            return []
        self.prepared_geometry = prepared_geometry
        tri_surface = Path(case_dir) / 'constant' / 'triSurface'
        tri_surface.mkdir(parents=True, exist_ok=True)
        prior_path = tri_surface / '.foammesh-surfaces.json'
        prior = {}
        if prior_path.is_file():
            try:
                prior = json.loads(prior_path.read_text(encoding='utf-8'))
            except (OSError, json.JSONDecodeError):
                prior = {}
        records = []
        configured = []
        groups_by_geometry: dict[str, list[dict]] = {}
        for group in prepared_geometry.group_manifest.get('groups', ()):
            groups_by_geometry.setdefault(group['geometry_id'], []).append(
                dict(group))
        for source in prepared_geometry.manifest.get('sources', ()):
            source_name = source.get('surface_prepared_name') or source['prepared_name']
            source_hash = source.get('surface_sha256') or source['sha256']
            source_path = prepared_geometry.reference.root / 'sources' / source_name
            suffix = source_path.suffix.lower()
            if suffix not in {'.stl', '.obj', '.vtk', '.vtp'}:
                raise ValueError(
                    f'prepared surface representation is not supported by OpenFOAM: {suffix}')
            stable_name = f"surface_{source['geometry_id']}{suffix}"
            destination = tri_surface / stable_name
            temporary = destination.with_suffix(destination.suffix + '.tmp')
            shutil.copy2(source_path, temporary)
            copied_hash = _sha256_file(temporary)
            if copied_hash != source_hash:
                temporary.unlink(missing_ok=True)
                raise ValueError(f'prepared surface checksum mismatch: {source_name}')
            replace_retrying(temporary, destination)
            groups_by_geometry[source['geometry_id']] = self._drawn_groups(
                destination, groups_by_geometry.get(source['geometry_id'], ()))
            entry = {
                'geometry_id': source['geometry_id'],
                'name': f"surface_{source['geometry_id']}",
                'file': stable_name,
                'path': str(destination),
                'sha256': copied_hash,
                'bytes': destination.stat().st_size,
                'groups': tuple(
                    groups_by_geometry.get(source['geometry_id'], ())),
                'prepared_revision_id': prepared_geometry.reference.revision_id,
            }
            records.append(entry)
            configured.append({
                'name': entry['name'], 'file': stable_name,
                'groups': entry['groups'],
                'geometry_id': source['geometry_id']})
        self.surfaces = tuple(configured)
        records = self._write_pieces(tri_surface, records)
        owned_now = {item['file'] for item in records}
        owned_now.update(f'{name}.stl' for name in self._whole_files())
        for old in prior.get('surfaces', ()):
            old_name = old.get('file')
            if old_name and old_name not in owned_now:
                old_path = (tri_surface / old_name).resolve()
                if old_path.parent == tri_surface.resolve():
                    old_path.unlink(missing_ok=True)
                    self._drop_edges_of(old_path)
        document = {
            'schema_version': 1,
            'prepared_revision_id': prepared_geometry.reference.revision_id,
            'prepared_fingerprint': prepared_geometry.reference.fingerprint,
            'surfaces': records,
        }
        temporary_manifest = prior_path.with_suffix('.tmp')
        temporary_manifest.write_text(
            json.dumps(document, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        replace_retrying(temporary_manifest, prior_path)
        return records

    def _drawn_groups(self, staged: Path, groups) -> list[dict]:
        """*groups* without the solids the staged file draws no triangle of.

        DP-8123. snappyHexMesh stops at the first region of its dictionary
        that is not in the file: ``Unknown region name face4``. Where the file
        has none of the names they are no names of solids, and all stay.
        """
        groups = list(groups)
        drawn = _drawn_solids(staged) if len(groups) > 1 else set()
        if not any(drawn.intersection(self._source_regions(group))
                   for group in groups):
            return groups
        kept = []
        for group in groups:
            names = self._source_regions(group)
            if drawn.issuperset(names):
                kept.append(group)
                continue
            shown = str(group.get('display_name') or names[0])
            if drawn.isdisjoint(names):
                self.warn(
                    'surface_without_triangles',
                    f'{shown} has no triangles, because it is too small for '
                    'the tessellation of the part. The mesh is made without '
                    'this boundary, and what is set on it is not used.',
                    severity='warning')
                continue
            kept.append({**group, 'source_refs': [
                ref for ref in group.get('source_refs') or ()
                if not isinstance(ref, dict)
                or str(ref.get('original_name') or '') in drawn
                or not ref.get('original_name')]})
        return kept

    def load_case_context(self, case_dir) -> dict:
        """Restore bounds and stable surface/group mappings for regeneration."""
        case_dir = Path(case_dir)
        manifest_path = (
            case_dir / 'system' / 'foammesh-dictionaries-manifest.json')
        if not manifest_path.is_file():
            raise FileNotFoundError(
                'The settings of this mesh are not written to the case yet. '
                'Run Base grid first.')
        document = json.loads(manifest_path.read_text(encoding='utf-8'))
        bbox = document.get('bbox')
        if not isinstance(bbox, list) or len(bbox) != 6:
            raise ValueError(
                'dictionary manifest has no reusable bounding-box contract; '
                'regenerate dictionaries once')
        from foammesh.core.geometry import BBox
        self.bbox = BBox(*(float(value) for value in bbox))
        self.case_dir = case_dir
        fluid_seed = document.get('fluid_seed')
        self._restored_fluid_seed = (
            tuple(float(value) for value in fluid_seed)
            if isinstance(fluid_seed, list) and len(fluid_seed) == 3
            else None)
        surfaces_path = (
            case_dir / 'constant' / 'triSurface' /
            '.foammesh-surfaces.json')
        if surfaces_path.is_file():
            surfaces_document = json.loads(
                surfaces_path.read_text(encoding='utf-8'))
            self.surfaces = tuple({
                'name': item['name'],
                'file': item['file'],
                'groups': tuple(item.get('groups', ())),
                'geometry_id': item.get('geometry_id'),
                **{name: True for name in ('piece', 'left_out')
                   if item.get(name)},
            } for item in surfaces_document.get('surfaces', ()))
        return document

    @staticmethod
    def _require_current_staged_surfaces(case_dir) -> None:
        """Refuse to reuse tri-surfaces staged from a superseded revision.

        ``regenerate_stage`` restores the staged surface set from the
        tri-surface sidecar. Preparing geometry again mints a new revision
        without restaging, so without this check a stage rerun would mesh the
        previous geometry while reporting success.
        """
        case_dir = Path(case_dir)
        staged_path = (
            case_dir / 'constant' / 'triSurface' / '.foammesh-surfaces.json')
        current_path = (
            case_dir / 'foammesh' / 'geometry' / 'prepared' / 'current.json')
        if not staged_path.is_file() or not current_path.is_file():
            return
        try:
            staged = json.loads(staged_path.read_text(encoding='utf-8'))
            current = json.loads(current_path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            return
        staged_revision = staged.get('prepared_revision_id')
        current_revision = current.get('revision_id')
        if (staged_revision and current_revision
                and staged_revision != current_revision):
            raise ValueError(
                'The geometry was prepared again after the surfaces of this '
                'mesh were written. Run Base grid again first.')

    def regenerate_stage(self, case_dir, stage: str, *,
                         castellation: bool | None = None,
                         snap: bool | None = None,
                         layers: bool | None = None) -> DictionaryManifest:
        """Regenerate current-stage dictionaries without touching mesh output."""
        case_dir = Path(case_dir)
        previous = self.load_case_context(case_dir)
        self._require_current_staged_surfaces(case_dir)
        self._refuse_pieces_of_other_roles()
        system = case_dir / 'system'
        # Plan 37 UF19. A surfaceFeatures setting the writer refuses (an
        # inverted subset box, a missing added feature file) must stop feature
        # extraction, not the regeneration of every other stage. Every
        # renderer still runs, as it always did, so the manifest carries the
        # warnings of the whole setup; only that one refusal is tolerated
        # outside its own stage (the stale-dependency check guards the rest).
        # DP-8157. The base grid and the feature edges do not wait for what
        # is set on the Refinement page either.
        renderers = {
            'blockMesh': lambda: {'blockMeshDict': self.block_mesh_dict()},
            'surfaceFeatures': lambda: {
                'surfaceFeaturesDict': self.surface_features_dict()},
            'castellation': lambda: {
                'snappyHexMeshDict': self.snappy_hex_mesh_dict(
                    castellation=True, snap=False, layers=False)},
            'snappyHexMesh': lambda: {
                'snappyHexMeshDict': self.snappy_hex_mesh_dict(
                    castellation=(
                        True if castellation is None else castellation),
                    snap=True if snap is None else snap,
                    layers=False if layers is None else layers)},
            'snap': lambda: {'snappyHexMeshDict': self.snappy_hex_mesh_dict(
                castellation=False, snap=True, layers=False)},
            'layers': lambda: {
                'snappyHexMeshDict': self.snappy_hex_mesh_dict(
                    castellation=False, snap=False, layers=True)},
            'checkMesh': lambda: {},
        }
        if stage not in renderers:
            raise ValueError(f'unknown dictionary regeneration stage: {stage}')
        rendered: dict = {}
        for other, render in renderers.items():
            if other == stage:
                rendered = render()
                if self._layers_never_kept and (stage == 'layers' or (
                        stage == 'snappyHexMesh' and layers)):
                    raise ValueError(self._layers_never_kept)   # DP-8186
                continue
            try:
                render()
            except ValueError as error:
                if other != 'surfaceFeatures' and not (
                        stage in ('blockMesh', 'surfaceFeatures')
                        and getattr(error, 'on_refinement', False)):
                    raise
        if stage == 'surfaceFeatures':
            self.stage_added_features(case_dir)
            self.stage_feature_pieces(case_dir)
        entries_by_name = {
            str(item['name']): dict(item)
            for item in previous.get('files', ())}
        for name, text in rendered.items():
            text = self._exact_surfaces(text)
            destination = system / name
            temporary = destination.with_suffix(destination.suffix + '.tmp')
            temporary.write_text(text, encoding='utf-8')
            content = temporary.read_bytes()
            replace_retrying(temporary, destination)
            entries_by_name[name] = {
                'name': name,
                'path': str(destination),
                'sha256': hashlib.sha256(content).hexdigest(),
                'bytes': len(content),
            }
        entries = tuple(
            entries_by_name[name] for name in sorted(entries_by_name))
        manifest = DictionaryManifest(
            entries,
            f'{self.target.flavor.value}-{self.target.version}',
            tuple(previous.get('surfaces', ())),
            self._restored_fluid_seed,
            # DP-1099. The restored geometry extent, as generation recorded it.
            self._bbox_tuple(self.bbox),
            self._configuration_sha256(),
            {
                _dictionary_stage(item['name']): str(item['sha256'])
                for item in entries
            },
            tuple(self.warnings), self.cell_limit_source)
        temporary_manifest = (
            system / '.foammesh-dictionaries-manifest.tmp')
        temporary_manifest.write_text(
            json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + '\n',
            encoding='utf-8')
        replace_retrying(
            temporary_manifest,
            system / 'foammesh-dictionaries-manifest.json')
        return manifest

    @staticmethod
    def snapshot_run_dictionaries(case_dir) -> Path:
        """Record the exact generated inputs used by the last accepted run."""
        case_dir = Path(case_dir)
        system = case_dir / 'system'
        manifest_path = system / 'foammesh-dictionaries-manifest.json'
        if not manifest_path.is_file():
            raise FileNotFoundError('dictionary manifest is unavailable')
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        files = {}
        for item in manifest.get('files', ()):
            path = Path(item['path'])
            if not path.is_absolute():
                path = case_dir / path
            if path.is_file():
                files[item['name']] = path.read_text(encoding='utf-8')
        document = {
            'schema_version': 1,
            'configuration_sha256': manifest.get('configuration_sha256'),
            'stage_sha256': manifest.get('stage_sha256', {}),
            'cell_limit_source': manifest.get('cell_limit_source'),
            'files': files,
        }
        destination = (
            case_dir / 'foammesh' / 'dictionaries' / 'last-run.json')
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix('.tmp')
        temporary.write_text(
            json.dumps(document, indent=2, sort_keys=True) + '\n',
            encoding='utf-8')
        replace_retrying(temporary, destination)
        return destination

    def stage_staleness(self, case_dir) -> dict[str, bool]:
        case_dir = Path(case_dir)
        self.case_dir = case_dir
        state_path = (
            case_dir / 'foammesh' / 'dictionaries' / 'stage-runs.json')
        state = {}
        if state_path.is_file():
            state = json.loads(state_path.read_text(encoding='utf-8')).get(
                'stages', {})
        if not state:
            return dict.fromkeys(self.STAGE_ORDER, False)
        with self._one_reading():
            return {
                stage: (
                    stage in state and
                    not self._stage_is_current(stage, state[stage]))
                for stage in self.STAGE_ORDER
            }

    def require_current_stage_dependencies(self, case_dir, stage: str) -> None:
        dependencies = {
            'surfaceFeatures': ('blockMesh',),
            'castellation': ('blockMesh', 'surfaceFeatures'),
            'snappyHexMesh': ('blockMesh', 'surfaceFeatures'),
            'snap': ('blockMesh', 'surfaceFeatures', 'castellation'),
            'layers': (
                'blockMesh', 'surfaceFeatures', 'castellation', 'snap'),
            'checkMesh': (),
            'blockMesh': (),
        }
        self.case_dir = Path(case_dir)
        state_path = (
            Path(case_dir) / 'foammesh' / 'dictionaries' /
            'stage-runs.json')
        if not state_path.is_file():
            return
        state = json.loads(state_path.read_text(encoding='utf-8')).get(
            'stages', {})
        with self._one_reading():
            stale = [
                dependency for dependency in dependencies.get(stage, ())
                if dependency in state and
                not self._stage_is_current(dependency, state[dependency])]
        if stale:
            # DP-8733. In the words of the window, and what to do.
            from foammesh.core.mesh.mesh_stage import step_name
            names = ' and '.join(filter(None, (
                ', '.join(map(step_name, stale[:-1])), step_name(stale[-1]))))
            one = len(stale) == 1
            raise ValueError(
                f'{names} {"is" if one else "are"} out of date: something '
                f'{"it was" if one else "they were"} made from has changed '
                f'since. Run {"it" if one else "them"} again'
                f'{"" if one else ", in that order"}, then run '
                f'{step_name(stage)}.')

    def mark_stage_run(self, case_dir, stage: str) -> Path:
        return self._mark_stages_run(case_dir, (stage,))

    def _mark_stages_run(self, case_dir, stages) -> Path:
        """Record *stages* as run on the configuration as it stands, with one
        reading of it and one write of the record (DP-7663)."""
        case_dir = Path(case_dir)
        self.case_dir = case_dir
        destination = (
            case_dir / 'foammesh' / 'dictionaries' / 'stage-runs.json')
        document = {'schema_version': 1, 'stages': {}}
        if destination.is_file():
            document = json.loads(destination.read_text(encoding='utf-8'))
        with self._one_reading():
            for stage in stages:
                document.setdefault('stages', {})[stage] = {
                    'input_sha256': self.stage_input_sha256(stage),
                    'configuration_sha256': self._configuration_sha256(),
                }
                extent = (self._block_extent() if stage == 'blockMesh'
                          else None)
                if extent is not None:
                    document['stages'][stage]['block_extent'] = extent
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix('.tmp')
        temporary.write_text(
            json.dumps(document, indent=2, sort_keys=True) + '\n',
            encoding='utf-8')
        replace_retrying(temporary, destination)
        return destination

    #: The mesh stages in the order OpenFOAM applies them. Re-running one
    #: makes every later one meaningless, so a reset takes them with it.
    STAGE_ORDER = ('blockMesh', 'surfaceFeatures', 'castellation',
                   'snap', 'layers', 'checkMesh')

    def clear_stage_runs(self, case_dir, stage: str) -> tuple[str, ...]:
        """Forget that ``stage`` -- and everything after it -- ever ran.

        R85. ``mark_stage_run`` had no counterpart, so a recorded run was
        permanent. The Base Grid page decided whether to offer Generate or
        Reset from "does ``constant/polyMesh/boundary`` exist", which every
        snappy stage keeps true because they all overwrite that one directory
        in place. Generate therefore vanished after the first blockMesh and
        never came back, and the Reset offered instead cleared a numbered time
        directory that the snappy path never writes. MEASURED on venturi.stl:
        Reset unloaded the viewport mesh, left the task on the checkmark, and
        the button stayed Reset -- so a base grid could not be regenerated
        after changing its cell counts, and a case whose mesh had been damaged
        could not be rebuilt from inside the product.

        Returns the stages actually forgotten.
        """
        case_dir = Path(case_dir)
        if stage not in self.STAGE_ORDER:
            raise ValueError(f'unknown mesh stage: {stage}')
        destination = (
            case_dir / 'foammesh' / 'dictionaries' / 'stage-runs.json')
        if not destination.is_file():
            return ()
        document = json.loads(destination.read_text(encoding='utf-8'))
        stages = document.setdefault('stages', {})
        removed = tuple(
            name for name in self.STAGE_ORDER[self.STAGE_ORDER.index(stage):]
            if name in stages)
        for name in removed:
            stages.pop(name, None)
        if not removed:
            return ()
        temporary = destination.with_suffix('.tmp')
        temporary.write_text(
            json.dumps(document, indent=2, sort_keys=True) + '\n',
            encoding='utf-8')
        replace_retrying(temporary, destination)
        return removed

    def mark_pipeline_run(self, case_dir) -> Path:
        return self._mark_stages_run(case_dir, self.STAGE_ORDER)

    def _written_as_the_last_run(self, snapshot: dict) -> dict:
        """The mesher's and the decomposition dictionary as the last run would
        write them now (DP-8443).

        A run says for itself which steps the mesher does, how many cores it
        uses and, with an automatic cell limit, how much memory is free. None
        of these is a setting, so they are taken from the last run: what is
        left between its dictionaries and these is what a person changed.
        """
        files = snapshot.get('files') or {}
        snappy = str(files.get('snappyHexMeshDict') or '')
        steps = {}
        for key, name in (('castellation', 'castellatedMesh'),
                          ('snap', 'snap'), ('layers', 'addLayers')):
            found = re.search(rf'^{name}\s+(\w+)\s*;', snappy, re.MULTILINE)
            if found:
                steps[key] = found[1] in ('true', 'on', 'yes')
        limit = re.search(r'\bmaxGlobalCells\s+(\d+)\s*;', snappy)
        if limit and snapshot.get('cell_limit_source') != 'user':
            self._memory_cell_capacity = int(limit[1])
        cores = re.search(r'^numberOfSubdomains\s+(\d+)\s*;',
                          str(files.get('decomposeParDict') or ''),
                          re.MULTILINE)
        written = {'snappyHexMeshDict': self.snappy_hex_mesh_dict(**steps)}
        try:
            written['decomposeParDict'] = self.decompose_par_dict(
                int(cores[1]) if cores else None)
        except ValueError:      # the split typed since fits other cores
            written['decomposeParDict'] = self.decompose_par_dict()
        return written

    @staticmethod
    def effective_dictionaries(case_dir, db=None) -> dict:
        """Return current generated text, last-run text, diffs, and warnings."""
        case_dir = Path(case_dir)
        manifest_path = (
            case_dir / 'system' / 'foammesh-dictionaries-manifest.json')
        if not manifest_path.is_file():
            raise FileNotFoundError(
                'generate dictionaries before opening the effective viewer')
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        current = {}
        for item in manifest.get('files', ()):
            path = Path(item['path'])
            if not path.is_absolute():
                path = case_dir / path
            if path.is_file():
                current[item['name']] = path.read_text(encoding='utf-8')
        configuration_sha = manifest.get('configuration_sha256')
        snapshot_path = (
            case_dir / 'foammesh' / 'dictionaries' / 'last-run.json')
        snapshot = {}
        if snapshot_path.is_file():
            snapshot = json.loads(snapshot_path.read_text(encoding='utf-8'))
        if db is not None:
            from foammesh.core.geometry import BBox
            preview = CaseBuilder(db, BBox(0, 1, 0, 1, 0, 1))
            preview.load_case_context(case_dir)
            current.update({
                'blockMeshDict': preview.block_mesh_dict(),
                'controlDict': preview.control_dict(),
                'surfaceFeaturesDict': preview.surface_features_dict(),
                **preview._written_as_the_last_run(snapshot),
            })
            configuration_sha = preview._configuration_sha256()
            stale_stages = preview.stage_staleness(case_dir)
            # The preview above regenerated every dictionary from the *current*
            # configuration, so its warnings describe what the user is looking
            # at. The manifest's describe whatever was generated last. Showing
            # the manifest's beside freshly regenerated text would attribute
            # old substitutions to new dictionaries -- and miss new ones.
            warnings = list(preview.warnings)
        else:
            stale_stages = {}
            warnings = list(manifest.get('warnings', []))
        previous = dict(snapshot.get('files', {}))
        previous_sha = snapshot.get('configuration_sha256')
        diffs = {}
        for name in sorted(set(current) | set(previous)):
            diff = ''.join(difflib.unified_diff(
                previous.get(name, '').splitlines(keepends=True),
                current.get(name, '').splitlines(keepends=True),
                fromfile=f'last-run/{name}',
                tofile=f'current/{name}'))
            diffs[name] = diff
        return {
            'schema_version': 1,
            'target': manifest.get('target'),
            'configuration_sha256': configuration_sha,
            'generated_configuration_sha256':
                manifest.get('configuration_sha256'),
            'last_run_configuration_sha256': previous_sha,
            'stale_since_last_run': (
                previous_sha is not None and
                previous_sha != configuration_sha),
            'stale_stages': stale_stages,
            'stage_sha256': manifest.get('stage_sha256', {}),
            'warnings': warnings,
            'source_links': snappy_source_links(),
            'current': current,
            'last_run': previous,
            'diffs': diffs,
        }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _dictionary_stage(name: str) -> str:
    return {
        'blockMeshDict': 'blockMesh',
        'surfaceFeaturesDict': 'surfaceFeatures',
        'snappyHexMeshDict': 'snappyHexMesh',
        'decomposeParDict': 'decomposePar',
        'controlDict': 'control',
        'meshQualityDict': 'meshQuality',
    }.get(str(name), str(name))


def snappy_source_links() -> dict[str, tuple[str, ...]]:
    """Dictionary sections to their authoritative configuration fields."""
    return {
        'blockMeshDict/blocks': (
            'baseGrid/sizingMode', 'baseGrid/targetCellSize',
            'baseGrid/numCellsX', 'baseGrid/numCellsY',
            'baseGrid/numCellsZ', 'baseGrid/boundingHex6'),
        'surfaceFeaturesDict': (
            'castellation/refinementSurfaces/{id}/includedAngle',),
        'snappyHexMeshDict/castellatedMeshControls': (
            'castellation/*', 'geometry/{id}/castellationGroup',
            'geometry/{id}/surfaceRole', 'geometry/{id}/boundaryCategory',
            'geometry/{id}/meshPatchType', 'surfaceRelations/*',
            'geometry/{id}/cfdType', 'geometry/{id}/nonConformal',
            'geometry/{id}/interRegion'),
        'snappyHexMeshDict/snapControls': ('snap/*',),
        'snappyHexMeshDict/addLayersControls': (
            'addLayers/*', 'geometry/{id}/layerGroup',
            'geometry/{id}/slaveLayerGroup'),
        'snappyHexMeshDict/meshQualityControls': ('meshQuality/*',),
        'decomposeParDict': ('mesh/execution/*',),
    }
