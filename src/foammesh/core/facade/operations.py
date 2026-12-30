"""Operation descriptor registry (§4.4) for discovery and confirmation policy.

Each registered operation carries validation intent, capability needs, impact
class, confirmation policy, timeout, artifact contract, recovery strategy, and
a structured result type. The registry backs ``GET /api/v1/operations`` and the
OpenAPI generation, and lets the dispatcher derive the confirmation class for a
plan without hard-coding it per call site.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum

from foammesh.core.naming import humanise_option

from .errors import ValidationFailedError
from .policy import ConfirmationClass, ImpactClass, confirmation_for


class OperationKind(str, Enum):
    """How the command scheduler must treat an operation (Plan 30 WP-08).

    ``query`` is the only kind that may skip the serialized write queue, so
    the rule that decides it is deliberately narrow: a READ impact *and* no
    artifact contract. An operation that declares an artifact writes a file
    even when reading is all it does to the configuration, and a file written
    beside a running mutation is exactly what the queue exists to prevent.
    """

    QUERY = 'query'
    MUTATION = 'mutation'
    JOB = 'job'


class ExecutionMode(str, Enum):
    READ = 'read'
    TRANSACTION = 'transaction'
    ARTIFACT = 'artifact'
    JOB = 'job'
    PRESENTATION = 'presentation'


@dataclass(frozen=True)
class OperationDescriptor:
    operation: str
    title: str
    scope: str                       # 'case' | 'application' | 'presentation'
    impact: ImpactClass
    summary: str = ''
    capabilities: tuple[str, ...] = ()      # required OpenFOAM utilities
    parameters_schema: dict = field(default_factory=dict)
    result_type: str = 'operation_result'
    artifact_contract: tuple[str, ...] = ()
    recovery: str = 'none'           # 'none' | 'undo' | 'restore_point'
    timeout_seconds: int | None = None
    reversible: bool = False
    execution_mode: ExecutionMode | None = None

    @property
    def confirmation(self) -> ConfirmationClass:
        return confirmation_for(self.impact)

    @property
    def kind(self) -> OperationKind:
        """``query`` bypasses the serial queue; ``mutation`` and ``job`` wait.

        Replaces the four-name ``UNSERIALIZED_OPERATIONS`` allowlist that
        F-09 measured: a cold Gmsh probe held the single write queue for about
        32 s, and every read the GUI asked for afterwards -- opening a dialog
        included -- waited behind it. The four names it used to carry are all
        READ with no artifact contract, so each of them is still a query.
        """
        if self.impact is ImpactClass.READ and not self.artifact_contract:
            return OperationKind.QUERY
        if self.impact is ImpactClass.EXPENSIVE_JOB:
            return OperationKind.JOB
        return OperationKind.MUTATION

    @property
    def mode(self) -> ExecutionMode:
        """Required observable side effect for conformance tests and clients."""
        if self.execution_mode is not None:
            return self.execution_mode
        if self.scope == 'presentation':
            return ExecutionMode.PRESENTATION
        if self.operation == 'job.cancel' or self.impact is ImpactClass.EXPENSIVE_JOB:
            return ExecutionMode.JOB
        if self.impact is ImpactClass.READ:
            return ExecutionMode.READ
        if self.impact is ImpactClass.REVERSIBLE_EDIT:
            return ExecutionMode.TRANSACTION
        return ExecutionMode.ARTIFACT

    def to_dict(self) -> dict:
        return {
            'operation': self.operation, 'title': self.title, 'scope': self.scope,
            'summary': self.summary, 'impact': self.impact.value,
            'confirmation': self.confirmation.value,
            'capabilities': list(self.capabilities),
            'parameters_schema': self.parameters_schema,
            'result_type': self.result_type,
            'artifact_contract': list(self.artifact_contract),
            'recovery': self.recovery, 'timeout_seconds': self.timeout_seconds,
            'reversible': self.reversible, 'execution_mode': self.mode.value,
            'kind': self.kind.value,
        }


class OperationRegistry:
    def __init__(self):
        self._by_id: dict[str, OperationDescriptor] = {}

    def register(self, descriptor: OperationDescriptor) -> OperationDescriptor:
        self._by_id[descriptor.operation] = descriptor
        return descriptor

    def __contains__(self, operation: str) -> bool:
        return operation in self._by_id

    def get(self, operation: str) -> OperationDescriptor | None:
        return self._by_id.get(operation)

    def descriptors(self) -> tuple[OperationDescriptor, ...]:
        return tuple(self._by_id[key] for key in sorted(self._by_id))

    def to_list(self) -> list[dict]:
        return [descriptor.to_dict() for descriptor in self.descriptors()]

    def openapi_paths(self) -> dict:
        """Minimal OpenAPI path stubs generated from the operation surface.

        DP-7291. One path for each operation, named in full. Listed by route,
        each operation wrote over the last one's entry.
        """
        paths = {}
        for descriptor in self.descriptors():
            paths[self._path_of(descriptor)] = {'post': {
                'operationId': descriptor.operation,
                'summary': descriptor.summary or descriptor.title,
                'x-impact': descriptor.impact.value,
                'x-confirmation': descriptor.confirmation.value,
                'x-execution-mode': descriptor.mode.value,
                'x-kind': descriptor.kind.value,
            }}
        return paths

    #: The operations that are routes of their own: no case is open yet, or
    #: none is left after them.
    LIFECYCLE_PATHS = {
        'case.create': '/api/v1/cases:create',
        'case.open': '/api/v1/cases:open',
        'case.close': '/api/v1/cases/{case_id}:close',
    }

    def _path_of(self, descriptor: OperationDescriptor) -> str:
        operation = descriptor.operation
        if operation in self.LIFECYCLE_PATHS:
            return self.LIFECYCLE_PATHS[operation]
        owner = {'application': 'application',
                 'presentation': 'cases/{case_id}/presentation',
                 }.get(descriptor.scope, 'cases/{case_id}')
        return f'/api/v1/{owner}/operations/{operation}:execute'


# DP-6563. The parameters of the operations that write a file, written down.
# Inference reads only a handler's own body, so every export published ``{}``
# (its destination is read in ``_destination``) or listed the in-process
# callables ``on_line``/``on_progress`` a GUI passes and no client can send.

def _destination_schema(description: str, *, required=True, **extra) -> dict:
    schema = {'type': 'object', 'properties': {
        'destination': {'type': 'string', 'description': description},
        **extra}}
    if required:
        schema['required'] = ['destination']
    return schema


_OVERWRITE = {'type': 'boolean', 'default': False,
              'description': 'replace an existing export of the same kind '
                             '(it is restored if the new export fails); in '
                             'an OpenFOAM case folder the mesh is replaced, '
                             'and fields, time folders, dictionaries and '
                             'other files are kept'}
_NO_OVERWRITE = 'an existing destination is refused; nothing is overwritten'


def _dataset_export_schema(what: str, suffix: str) -> dict:
    return _destination_schema(
        f'the {what} file to write ({suffix}); {_NO_OVERWRITE}')


def _collection_operations(collection_ids) -> list[OperationDescriptor]:
    descriptors = []
    for collection_id in collection_ids:
        descriptors.extend([
            OperationDescriptor(
                f'{collection_id}.create', f'Create {collection_id} entity', 'case',
                ImpactClass.REVERSIBLE_EDIT, reversible=True, recovery='undo',
                summary=f'Add a new entity to {collection_id}.'),
            OperationDescriptor(
                f'{collection_id}.patch', f'Edit {collection_id} entity', 'case',
                ImpactClass.REVERSIBLE_EDIT, reversible=True, recovery='undo',
                summary=f'Edit fields of an existing {collection_id} entity.'),
            OperationDescriptor(
                f'{collection_id}.remove', f'Remove {collection_id} entity', 'case',
                ImpactClass.DESTRUCTIVE, recovery='undo',
                summary=f'Remove an entity from {collection_id}.'),
        ])
    return descriptors


def _lifecycle_operations() -> list[OperationDescriptor]:
    return [
        OperationDescriptor('case.create', 'Create a case', 'case', ImpactClass.FILE_PRODUCING,
                            recovery='none',
                            summary='Create a new FoamMesh case at a path, with its '
                                    'mesher and target (engine_id, target_solver; each '
                                    'optional). Left out, the pair is OpenFOAM + '
                                    'snappyHexMesh; one given alone decides the other '
                                    '(SU2 gives Gmsh). SU2 with snappyHexMesh is '
                                    'refused with the reason. '
                                    'physics_preset fills its settings '
                                    'into the new case, as Apply preset '
                                    'does; the answer lists them.',
                            parameters_schema={
                                'type': 'object',
                                'properties': {
                                    'path': {'type': 'string'},
                                    'physics_preset': {
                                        'type': 'string',
                                        'enum': ['none', 'internal_flow',
                                                 'external_aero',
                                                 'heat_exchanger',
                                                 'rotating_zone']},
                                    'engine_id': {'type': 'string',
                                                  'enum': ['snappy', 'gmsh']},
                                    'target_solver': {'type': 'string',
                                                      'enum': ['openfoam', 'su2']},
                                },
                                'required': ['path'],
                            }),
        OperationDescriptor('case.open', 'Open a case', 'case', ImpactClass.READ,
                            summary='Attach a persistent session to an existing case. '
                                    'path may be a .foammesh version file: '
                                    'it is opened into its working '
                                    'folder, packed again at case.close and refused '
                                    'with the reason when another FoamMesh has it '
                                    'open.'),
        OperationDescriptor('case.close', 'Close a case', 'case', ImpactClass.READ),
        OperationDescriptor('case.classify', 'Classify a case', 'case', ImpactClass.READ),
        OperationDescriptor('case.save', 'Save the case', 'case', ImpactClass.FILE_PRODUCING),
        OperationDescriptor('case.copy', 'Copy the case', 'case', ImpactClass.FILE_PRODUCING,
                            artifact_contract=('case-copy',),
                            parameters_schema=_destination_schema(
                                'the folder the copy is made in',
                                carry_history={'type': 'boolean', 'default': False})),
        OperationDescriptor('case.archive', 'Archive the case', 'case', ImpactClass.FILE_PRODUCING,
                            artifact_contract=('archive',),
                            parameters_schema=_destination_schema(
                                'the archive to write; ends with .zip')),
        OperationDescriptor('case.take_over',
                            'Take over a case held by another computer', 'case',
                            ImpactClass.FILE_PRODUCING,
                            parameters_schema={'type': 'object', 'properties': {}},
                            summary='For a refusal whose holders name another '
                                    'computer that no longer works on the '
                                    'case. Holders on this computer stay.'),
        OperationDescriptor('case.clean.preview', 'Preview a clean', 'case', ImpactClass.READ),
        OperationDescriptor('case.clean', 'Clean the case', 'case', ImpactClass.DESTRUCTIVE,
                            recovery='none'),
        OperationDescriptor('case.parallel.redistribute', 'Redistribute the case', 'case',
                            ImpactClass.MESH_MUTATION, recovery='restore_point',
                            capabilities=('decomposePar', 'reconstructPar'),
                            artifact_contract=('mesh',)),
        OperationDescriptor('client_shell.terminal', 'Open terminal here', 'case',
                            ImpactClass.READ, capabilities=('blockMesh',)),
        OperationDescriptor('artifact.stage.clear', 'Clear a generated stage', 'case',
                            ImpactClass.DESTRUCTIVE, recovery='none'),
        OperationDescriptor('history.query', 'Query transaction history', 'case', ImpactClass.READ),
    ]


#: DP-8919. Parameters that are objects of operations whose schema is read
#: off their handler, which does not say so.
_OBJECT_PARAMETERS = {'geometry.prepared.create': ('preparation',)}


def refuse_other_than_objects(descriptor, parameters) -> None:
    """DP-8919. Refuse a list, a text or a number given for a parameter that
    is an object. The handler asked it for a name, and the caller was told of
    an internal error."""
    if descriptor is None:
        return
    declared = (descriptor.parameters_schema or {}).get('properties') or {}
    names = [name for name, one in declared.items()
             if isinstance(one, dict) and one.get('type') == 'object']
    names += _OBJECT_PARAMETERS.get(descriptor.operation, ())
    for name in names:
        value = (parameters or {}).get(name)
        if value and not isinstance(value, Mapping):
            raise ValidationFailedError(
                f'{name} must be an object of names and values, not '
                f'{type(value).__name__}', details={
                    'operation': descriptor.operation, 'parameter': name})


def _geometry_operations() -> list[OperationDescriptor]:
    return [
        OperationDescriptor('geometry.import', 'Import geometry', 'case', ImpactClass.MESH_MUTATION,
                            recovery='undo',
                            summary='Import a surface/volume geometry file. An import '
                                    'that makes the case (it holds no geometry yet) may '
                                    'name its mesher and target, engine_id and '
                                    'target_solver, each optional: they are written once '
                                    'the file is in. A case that already holds geometry '
                                    'refuses a different pair. The answer carries '
                                    'engine_id and target_solver.',
                            parameters_schema={
                                'type': 'object',
                                'properties': {
                                    'source': {'type': 'string'},
                                    'unit': {
                                        'type': 'string',
                                        'description': 'length unit of a '
                                        'file that does not state its own. '
                                        'Required from a connected program '
                                        'or the command line for STL, OBJ, '
                                        'BREP and other unit-less files; the '
                                        'refusal names a suggested unit. '
                                        'STEP and IGES state theirs'},
                                    'tessellation': {},
                                    'engine_id': {'type': 'string',
                                                  'enum': ['snappy', 'gmsh']},
                                    'target_solver': {'type': 'string',
                                                      'enum': ['openfoam', 'su2']},
                                },
                                'required': ['source'],
                            }),
        OperationDescriptor('geometry.import_foamcad', 'Load FoamCAD model', 'case',
                            ImpactClass.MESH_MUTATION, recovery='undo',
                            summary='Load a FoamCAD model (.foamcad): its geometry, surface '
                                    'names and types, zones and pairs, in one step. '
                                    'engine_id (the same choice as route) and '
                                    'target_solver, each optional, are the mesher and '
                                    'target the case is loaded for, written in the same '
                                    'step; left out, the case keeps its own.',
                            parameters_schema={
                                'type': 'object',
                                'properties': {
                                    'file': {'type': 'string'},
                                    'route': {'type': 'string', 'enum': ['gmsh', 'snappy']},
                                    'engine_id': {'type': 'string',
                                                  'enum': ['gmsh', 'snappy']},
                                    'target_solver': {'type': 'string',
                                                      'enum': ['openfoam', 'su2']},
                                    'resolve': {
                                        'oneOf': [
                                            {'type': 'string',
                                             'enum': ['keep_mine', 'take_theirs']},
                                            {'type': 'object', 'additionalProperties': {
                                                'type': 'string',
                                                'enum': ['keep_mine', 'take_theirs']}},
                                        ]},
                                },
                                'required': ['file'],
                            }),
        OperationDescriptor('geometry.primitive.create', 'Create geometry primitive', 'case',
                            ImpactClass.REVERSIBLE_EDIT, reversible=True, recovery='undo'),
        OperationDescriptor('geometry.edit', 'Edit geometry', 'case',
                            ImpactClass.REVERSIBLE_EDIT, reversible=True, recovery='undo'),
        OperationDescriptor('geometry.delete', 'Delete geometry', 'case',
                            ImpactClass.DESTRUCTIVE, recovery='undo'),
        OperationDescriptor('geometry.diagnostics', 'Geometry diagnostics', 'case', ImpactClass.READ),
        OperationDescriptor('geometry.readiness', 'Geometry readiness report', 'case',
                            ImpactClass.READ, artifact_contract=('readiness_report',)),
        OperationDescriptor('geometry.fluid_seed.suggest',
                            'Suggest an interior fluid seed', 'case',
                            ImpactClass.READ),
        # R164. The Region page took any point as the material point with no
        # test that it lies inside the geometry, and the failure surfaced
        # several tasks later as an unexplained meshing error. This is the
        # same probe the launch validation uses, asked early enough to be
        # useful.
        OperationDescriptor('geometry.fluid_seed.check',
                            'Check a fluid seed against the geometry', 'case',
                            ImpactClass.READ),
        # Plan 36 RP7. "How many fluid regions?" answered from the spaces the
        # surfaces cut the domain box into (RP5). Detection reports progress
        # and can be cancelled as a job, but writes nothing; `apply` writes
        # the regions the user accepted, as one undoable change.
        OperationDescriptor('geometry.fluid_regions.detect',
                            'Detect the fluid spaces of the domain', 'case',
                            ImpactClass.READ,
                            summary='Label every connected space the surfaces '
                                    'cut the domain box into, and propose '
                                    '`count` region seeds.',
                            parameters_schema={
                                'type': 'object', 'properties': {
                                    'count': {'type': 'integer', 'minimum': 1},
                                    'external': {'type': 'boolean'},
                                    'resolution': {'type': 'number',
                                                   'exclusiveMinimum': 0},
                                    'job_id': {'type': 'string'},
                                    'request_id': {'type': 'string'}},
                                'required': ['count']}),
        OperationDescriptor('geometry.fluid_regions.apply',
                            'Create the proposed fluid regions', 'case',
                            ImpactClass.REVERSIBLE_EDIT, reversible=True,
                            recovery='undo',
                            summary='Write the accepted regions in one '
                                    'transaction. snappy: name, type and '
                                    'seed. Gmsh (RP11): the solids, typed by '
                                    'region_uuid.',
                            parameters_schema={
                                'type': 'object', 'properties': {
                                    'regions': {'type': 'array'},
                                    'solids': {'type': 'array'},
                                    'ids': {'type': 'array',
                                            'items': {'type': 'integer'}},
                                    # RP13 #3: the detection the ids number.
                                    'detection_id': {'type': 'string'},
                                    'external': {'type': 'boolean'},
                                    'resolution': {'type': 'number'},
                                    'type': {'type': 'string',
                                             'enum': ['fluid', 'solid',
                                                      'excluded']},
                                    'replace': {'type': 'boolean'}}}),
        # Plan 36 RP7 (D7). Whether the "How many fluid regions?" panel opens
        # by itself: once per case, while the case has no regions and a
        # closed surface. `record` notes the offer in the case's cache
        # folder -- beside the detection field, outside the case's
        # fingerprint and history -- so the question is not asked twice.
        OperationDescriptor('geometry.fluid_regions.offer',
                            'Whether to ask how many fluid regions', 'case',
                            ImpactClass.READ,
                            summary='Answer whether the fluid-region question '
                                    'should open by itself, and optionally '
                                    'note that it was asked.',
                            parameters_schema={
                                'type': 'object', 'properties': {
                                    'record': {'type': 'boolean'}}}),
        # Plan 36 RP8. Which space each region's seed sits in, read from the
        # last labelling of the domain (detection or a launch). Never labels:
        # without a labelling it says so, and the regions table waits.
        OperationDescriptor('geometry.fluid_regions.seeds',
                            'Which space each region seed is in', 'case',
                            ImpactClass.READ,
                            summary='For every region: its space, the '
                                    "space's volume, and the region that "
                                    'already holds that space, if any.'),
        OperationDescriptor('geometry.rename',
                            'Rename a geometry and its boundary patch', 'case',
                            ImpactClass.REVERSIBLE_EDIT, reversible=True),
        OperationDescriptor(
            'geometry.rename_many', 'Rename several boundaries', 'case',
            ImpactClass.REVERSIBLE_EDIT, reversible=True,
            summary='New names for the rows geometry_ids, in one step: by '
                    'prefix (prefix, start), replace (find, replace) or '
                    'position (the side of its body each lies on); or names, '
                    'a name for each row. preview answers with the names and '
                    'changes nothing.',
            parameters_schema={'type': 'object', 'properties': {
                'geometry_ids': {'type': 'array'},
                'by': {'type': 'string',
                       'enum': ['prefix', 'replace', 'position']},
                'prefix': {'type': 'string'},
                'start': {'type': 'integer'},
                'find': {'type': 'string'},
                'replace': {'type': 'string'},
                'names': {'type': 'object'},
                'preview': {'type': 'boolean'}}}),
        OperationDescriptor('geometry.patches.list',
                            'List the boundary patches', 'case',
                            ImpactClass.READ),
        OperationDescriptor('geometry.patches.rename',
                            'Rename a boundary patch', 'case',
                            ImpactClass.REVERSIBLE_EDIT, reversible=True),
        OperationDescriptor('geometry.patches.merge',
                            'Merge boundary patches into one', 'case',
                            ImpactClass.REVERSIBLE_EDIT, reversible=True),
        OperationDescriptor('geometry.patches.split',
                            'Split a merged boundary patch', 'case',
                            ImpactClass.REVERSIBLE_EDIT, reversible=True),
        OperationDescriptor('geometry.patches.split_by_angle',
                            'Split a surface into boundaries by feature angle',
                            'case', ImpactClass.MESH_MUTATION,
                            recovery='artifact_backup'),
        OperationDescriptor('geometry.cad.convert_to_surface',
                            'Convert CAD sources to surface files',
                            'case', ImpactClass.MESH_MUTATION,
                            recovery='artifact_backup'),
        OperationDescriptor('geometry.split_interfaces',
                            'Cut an assembly into its interfaces and outer skin',
                            'case', ImpactClass.MESH_MUTATION,
                            recovery='artifact_backup'),
        OperationDescriptor(
            'geometry.surface_intent.auto_pair',
            'Pair touching walls automatically', 'case',
            ImpactClass.MESH_MUTATION, recovery='artifact_backup',
            summary='The Automatic choice of the surface dialog: find the '
                    'surfaces of other bodies that '
                    'touch geometry_ids (every surface when absent) and make '
                    'each touching pair a region interface of surface_role. '
                    'regionInterfaceConformal cuts the triangles both bodies '
                    'share into one surface named <a>_to_<b> and pairs it '
                    '(as geometry.split_interfaces); regionInterfaceNonConformal '
                    'keeps both walls and pairs them, each body its own side. '
                    'Walls that touch but share no triangles cannot be cut and '
                    'are listed under skipped with the reason. preview '
                    'measures and writes nothing.',
            parameters_schema={
                'type': 'object', 'additionalProperties': False,
                'required': ['surface_role'],
                'properties': {
                    'surface_role': {'type': 'string', 'enum': [
                        'regionInterfaceConformal',
                        'regionInterfaceNonConformal']},
                    'geometry_ids': {'type': 'array', 'items': {
                        'type': ['string', 'integer']}},
                    'preview': {'type': 'boolean'}}}),
        OperationDescriptor('quality.tolerance.get',
                            'Read the project fidelity tolerance', 'case',
                            ImpactClass.READ),
        OperationDescriptor('quality.tolerance.set',
                            'Set the project fidelity tolerance', 'case',
                            ImpactClass.REVERSIBLE_EDIT, reversible=True),
        OperationDescriptor('geometry.preparation.decide', 'Record geometry preparation decision',
                            'case', ImpactClass.REVERSIBLE_EDIT, reversible=True,
                            recovery='undo'),
        OperationDescriptor('geometry.classify', 'Classify geometry', 'case', ImpactClass.READ),
        OperationDescriptor('geometry.split', 'Split geometry components', 'case',
                            ImpactClass.MESH_MUTATION, recovery='artifact_backup'),
        OperationDescriptor('geometry.combine', 'Combine geometry components', 'case',
                            ImpactClass.MESH_MUTATION, recovery='artifact_backup'),
        OperationDescriptor('geometry.transform', 'Transform geometry', 'case',
                            ImpactClass.MESH_MUTATION, recovery='artifact_backup'),
        OperationDescriptor('geometry.repair', 'Repair a surface', 'case', ImpactClass.MESH_MUTATION,
                            recovery='undo'),
        OperationDescriptor('geometry.repair.suggest', 'Suggest geometry repair plan', 'case',
                            ImpactClass.READ),
        OperationDescriptor('geometry.repair.preview', 'Preview geometry repair plan', 'case',
                            ImpactClass.READ),
        OperationDescriptor('geometry.repair.apply', 'Apply geometry repair plan', 'case',
                            ImpactClass.MESH_MUTATION, recovery='artifact_revision'),
        OperationDescriptor('geometry.repair.rollback', 'Restore a geometry revision', 'case',
                            ImpactClass.REVERSIBLE_EDIT, reversible=True,
                            recovery='artifact_revision'),
        OperationDescriptor('geometry.wrap.preview', 'Estimate experimental surface wrap', 'case',
                            ImpactClass.READ),
        OperationDescriptor('geometry.wrap.estimate', 'Size experimental surface wrap grid', 'case',
                            ImpactClass.READ),
        OperationDescriptor('geometry.wrap.apply', 'Apply experimental surface wrap', 'case',
                            ImpactClass.MESH_MUTATION, recovery='artifact_revision'),
        OperationDescriptor('geometry.prepare.cancel', 'Cancel geometry preparation', 'case',
                            ImpactClass.READ,
                            summary='Stop repair or wrap at the next stage boundary.'),
        OperationDescriptor('geometry.prepared.create', 'Freeze prepared geometry', 'case',
                            ImpactClass.FILE_PRODUCING,
                            artifact_contract=('prepared-geometry', 'group-manifest')),
        OperationDescriptor('geometry.prepared.load', 'Load prepared geometry', 'case',
                            ImpactClass.READ),
        OperationDescriptor('geometry.prepared.current', 'Get selected prepared geometry',
                            'case', ImpactClass.READ),
        OperationDescriptor('geometry.prepared.select', 'Select prepared geometry',
                            'case', ImpactClass.FILE_PRODUCING,
                            artifact_contract=('prepared-geometry-selection',)),
        # Plan 33 GEO-08. The counterpart of `create`: unlocking the
        # geometry step throws the published revision away, because the
        # meshers read it and it describes a file the reader is replacing.
        # FILE_PRODUCING rather than DESTRUCTIVE -- the revision folders are
        # kept and `select` can bring one back, so what this unwrites is the
        # selection, not the work.
        OperationDescriptor('geometry.prepared.discard',
                            'Discard prepared geometry', 'case',
                            ImpactClass.FILE_PRODUCING,
                            artifact_contract=('prepared-geometry-selection',),
                            summary='Reopen preparation after the geometry '
                                    'it described has changed.'),
    ]


def _workflow_operations() -> list[OperationDescriptor]:
    return [
        OperationDescriptor('mesh.engine.list', 'List the meshers', 'case',
                            ImpactClass.READ),
        OperationDescriptor('mesh.engine.probe', 'Probe a mesher', 'case',
                            ImpactClass.READ),
        OperationDescriptor('openfoam.runtime.diagnostics',
                            'OpenFOAM 13 runtime diagnostics', 'case',
                            ImpactClass.READ),
        OperationDescriptor('mesh.execution.decomposition_methods',
                            'Decomposition methods this runtime has', 'case',
                            ImpactClass.READ,
                            summary='Every decomposition method the writer '
                                    'can write, each said to be available '
                                    'only when the selected OpenFOAM runtime '
                                    'ships the library it needs.'),
        OperationDescriptor('mesh.execution.plan',
                            'What the next run will run on', 'case',
                            ImpactClass.READ,
                            summary='Serial or parallel, on how many '
                                    'workers, and whether the CPU ceiling '
                                    'cut the request down — resolved by the '
                                    'same allocator the run uses.'),
        OperationDescriptor('mesh.engine.workflow', 'Describe the mesher steps', 'case',
                            ImpactClass.READ),
        OperationDescriptor('mesh.engine.select', 'Change mesher', 'case',
                            ImpactClass.REVERSIBLE_EDIT, reversible=True, recovery='undo',
                            summary='Change mesher…: choose the '
                                    'mesher of the case, engine_id snappy '
                                    'or gmsh, and with target_solver '
                                    '(openfoam or su2; left out, it stays) '
                                    'the target, in the same step. '
                                    'dry_run answers the preview '
                                    'and change {new_version, project, '
                                    'current_version, version, '
                                    'new_version_available, '
                                    'here_only_reason, foamcad, text}: what '
                                    'carries over, what is made again and '
                                    'where the change lands. new_version '
                                    '(default true for a saved version of a '
                                    'project, false otherwise) makes the '
                                    'next version <model>-vN+1, changes the '
                                    'mesher there and answers it as version '
                                    '{name, path, model, number, project, '
                                    'engine_id, target_solver}; the open '
                                    'version keeps its mesher and its mesh. '
                                    'new_version false changes the open '
                                    'case. A case made from a FoamCAD model '
                                    'loads its geometry again for the new '
                                    'mesher from the same file (file names '
                                    'it when it has moved; refused with '
                                    'file_missing otherwise). Refused with '
                                    'no_version (new_version true on an '
                                    'untitled case or outside a project), '
                                    'project_unusable or '
                                    'invalid_new_version (not a boolean). '
                                    'confirmed and '
                                    'retained_artifacts are as before.'),
        OperationDescriptor('mesh.target_solver.get', 'Read the target',
                            'case', ImpactClass.READ),
        OperationDescriptor('mesh.target_solver.set', 'Select the target',
                            'case', ImpactClass.REVERSIBLE_EDIT, reversible=True,
                            recovery='undo',
                            summary='Record which solver this mesh is for. '
                                    'Decides which meshers are offered, which '
                                    'quality check runs and which export '
                                    'format is the default. engine_id '
                                    '(optional) writes the mesher in the same '
                                    'transaction, for a case that holds no '
                                    'geometry yet (the sheet that asks for '
                                    'both when an import makes the case); a '
                                    'case with geometry changes its mesher '
                                    'with mesh.engine.select.',
                            parameters_schema={
                                'type': 'object',
                                'properties': {
                                    'target_solver': {
                                        'type': 'string',
                                        'enum': ['unselected', 'openfoam', 'su2']},
                                    'engine_id': {'type': 'string',
                                                  'enum': ['snappy', 'gmsh']},
                                },
                                'required': ['target_solver'],
                            }),
        OperationDescriptor('mesh.plan.derive', 'Derive meshing execution plan', 'case',
                            ImpactClass.READ),
        OperationDescriptor('mesh.gmsh.run', 'Run Gmsh and publish the mesh', 'case',
                            ImpactClass.EXPENSIVE_JOB,
                            capabilities=('gmsh', 'checkMesh'),
                            recovery='restore_point',
                            artifact_contract=('gmsh-run', 'mesh'),
                            summary='Write the job, run Gmsh in the qualified '
                                    'runtime, publish constant/polyMesh, and '
                                    'record requested against achieved.'),
        OperationDescriptor('mesh.gmsh.runs', 'List Gmsh runs', 'case',
                            ImpactClass.READ),
        OperationDescriptor('mesh.runs', 'List the runs of both engines',
                            'case', ImpactClass.READ),
        # Plan 31 CP-05 item 4. Accepting a candidate is not the same act as
        # making one, and it used to be spelled as one: **Accept anyway** ran
        # `mesh.gmsh.run` again, so the mesh that got accepted was never the
        # mesh that was inspected. This names the candidate it is about and
        # publishes that one. No `gmsh` capability, because nothing is meshed
        # -- only checkMesh, on the polyMesh this publishes.
        OperationDescriptor('mesh.run.accept', 'Accept a stored candidate mesh',
                            'case', ImpactClass.FILE_PRODUCING,
                            capabilities=('checkMesh',),
                            recovery='restore_point',
                            artifact_contract=('gmsh-run', 'mesh'),
                            summary='Publish the run being inspected as the '
                                    'case mesh, recording any override '
                                    'against the report that run wrote.'),
        OperationDescriptor('mesh.workflow.task_state', 'Engine task states', 'case',
                            ImpactClass.READ, result_type='task_state'),
        # Plan 30 WP-08 (F-22). One task page used to cost three synchronous
        # facade calls -- the workflow descriptor twice and the task state
        # once -- every time the graph moved. This is the whole page in one
        # query: the task, the titles its prerequisites are named by, and its
        # live status and warnings.
        OperationDescriptor('mesh.workflow.task_page',
                            'Everything one task page draws', 'case',
                            ImpactClass.READ, result_type='task_page',
                            summary='The task descriptor, the workflow task '
                                    'titles, and the live status and warnings '
                                    'of this task, in one read.'),
        OperationDescriptor('mesh.workflow.task_transition',
                            'Apply an engine task lifecycle transition', 'case',
                            ImpactClass.FILE_PRODUCING, recovery='none',
                            artifact_contract=('workflow-task-state',),
                            summary='Accept, configure, skip, revert, or fail one '
                                    'engine workflow task and persist the state.'),
        # Plan 37 UF5. The previews list what an unlock or an undo would
        # reset and cost; the other two do it, under the case mutation lease,
        # through a PREPARED/COMMITTED manifest that a crash resumes or rolls
        # back.
        OperationDescriptor('mesh.workflow.unlock_preview',
                            'Preview unlocking a step', 'case', ImpactClass.READ,
                            summary='The steps an unlock would reopen, the '
                                    'results it would set aside and their disk '
                                    'cost, and whether it is refused.'),
        OperationDescriptor('mesh.workflow.unlock',
                            'Unlock a step and discard later results', 'case',
                            ImpactClass.FILE_PRODUCING, recovery='restore_point',
                            artifact_contract=('workflow-task-state',),
                            summary='Reopen a published step and its dependants, '
                                    'keeping one restore point of the mesh, '
                                    'settings and task states.'),
        OperationDescriptor('mesh.workflow.undo_unlock_preview',
                            'Preview restoring the previous mesh', 'case',
                            ImpactClass.READ,
                            summary='The settings, task states and mesh an undo '
                                    'would put back, and whether it is refused.'),
        OperationDescriptor('mesh.workflow.undo_unlock',
                            'Restore the previous mesh and settings', 'case',
                            ImpactClass.FILE_PRODUCING, recovery='restore_point',
                            artifact_contract=('workflow-task-state', 'mesh'),
                            summary='Put back the mesh, settings and task states '
                                    'the last unlock set aside.'),
        # Plan 37 UF17. Change the core count of a decomposed mesh: v13
        # redistributePar -parallel on a staging copy, validated and then
        # swapped in by rename; the core-count setting is published last.
        OperationDescriptor('mesh.redistribute.preview',
                            'Preview changing the core count', 'case',
                            ImpactClass.READ,
                            parameters_schema={
                                'type': 'object', 'properties': {
                                    'ranks': {'type': 'integer', 'minimum': 1},
                                    'expected_revision': {'type': 'string'}},
                                'required': ['ranks']},
                            summary='The global mesh of the processor cases, the '
                                    'ranks the change runs on, what it cannot '
                                    'carry and its disk cost, or why it is '
                                    'refused.'),
        OperationDescriptor('mesh.redistribute',
                            'Change the core count of the decomposed mesh',
                            'case', ImpactClass.EXPENSIVE_JOB,
                            capabilities=('redistributePar', 'mpirun', 'checkMesh'),
                            parameters_schema={
                                'type': 'object', 'properties': {
                                    'ranks': {'type': 'integer', 'minimum': 1},
                                    'expected_revision': {'type': 'string'}},
                                'required': ['ranks']},
                            recovery='restore_point',
                            artifact_contract=('mesh',),
                            summary='Redistribute the processor cases over a '
                                    'new number of cores, preserving the global '
                                    'mesh, zones and fields, and set the core '
                                    'count to match.'),
        OperationDescriptor('workflow.status','Workflow status', 'case', ImpactClass.READ),
        OperationDescriptor('workflow.start_authored', 'Start authored workflow', 'case',
                            ImpactClass.MESH_MUTATION, recovery='restore_point'),
        OperationDescriptor('workflow.return_to_external', 'Return to external workflow', 'case',
                            ImpactClass.MESH_MUTATION, recovery='restore_point'),
        OperationDescriptor('workflow.generate_dictionaries', 'Generate dictionaries', 'case',
                            ImpactClass.FILE_PRODUCING, artifact_contract=('dictionaries',)),
        OperationDescriptor(
            'workflow.effective_dictionaries', 'Effective dictionaries',
            'case', ImpactClass.READ, artifact_contract=('dictionaries',)),
        OperationDescriptor('workflow.run_stage', 'Run a meshing stage', 'case',
                            ImpactClass.EXPENSIVE_JOB, capabilities=('blockMesh', 'snappyHexMesh'),
                            recovery='restore_point', artifact_contract=('mesh',)),
        OperationDescriptor(
            'workflow.reset_stage', 'Reset a meshing stage', 'case',
            ImpactClass.DESTRUCTIVE, recovery='none',
            artifact_contract=('mesh',),
            summary='Discard a meshing stage and everything built on it so '
                    'it can be run again.'),
        OperationDescriptor(
            'workflow.run_pipeline', 'Run the mesher (resource-aware)',
            'case', ImpactClass.EXPENSIVE_JOB,
            capabilities=('blockMesh', 'surfaceFeatures', 'snappyHexMesh',
                          'checkMesh', 'decomposePar', 'reconstructPar',
                          'mpirun'),
            recovery='restore_point', artifact_contract=('mesh-state', 'mesh')),
    ]


def _mesh_operations() -> list[OperationDescriptor]:
    return [
        OperationDescriptor('mesh.info', 'Mesh info', 'case', ImpactClass.READ),
        OperationDescriptor('mesh.canonical.info', 'Canonical mesh info', 'case',
                            ImpactClass.READ),
        OperationDescriptor('mesh.canonical.validate', 'Validate canonical mesh', 'case',
                            ImpactClass.READ),
        OperationDescriptor('mesh.canonical.export.openfoam', 'Export canonical OpenFOAM mesh',
                            'case', ImpactClass.MESH_MUTATION, recovery='restore_point',
                            artifact_contract=('polyMesh',),
                            parameters_schema=_destination_schema(
                                'the polyMesh folder inside the case '
                                '(default constant/polyMesh)', required=False,
                                artifact_id={'type': 'string'})),
        OperationDescriptor('quality.canonical', 'Evaluate canonical mesh quality', 'case',
                            ImpactClass.FILE_PRODUCING,
                            artifact_contract=('canonical-quality',)),
        OperationDescriptor('quality.canonical.failed_set.export',
                            'Export canonical failed set', 'case',
                            ImpactClass.FILE_PRODUCING,
                            artifact_contract=('canonical-failed-set',),
                            parameters_schema=dict(_destination_schema(
                                'the file the failed cells are written to',
                                artifact_id={'type': 'string'},
                                metric={'type': 'string'}),
                                required=['metric', 'destination'])),
        OperationDescriptor('mesh.canonical.selection_capabilities',
                            'Canonical selection capabilities', 'case', ImpactClass.READ),
        OperationDescriptor('mesh.check', 'Check mesh quality', 'case', ImpactClass.EXPENSIVE_JOB,
                            capabilities=('checkMesh',), artifact_contract=('quality',)),
        # Plan 28 WP4. The SU2 counterpart of `mesh.check`: same report,
        # same QA row, no `capabilities` -- it is arithmetic over the
        # polyMesh, so it needs no OpenFOAM runtime to reach a verdict.
        OperationDescriptor('quality.su2_readiness',
                            'Check the mesh is readable by SU2', 'case',
                            ImpactClass.READ,
                            artifact_contract=('quality',)),
        # Plan 41 GN25b S3. The automatic size field. Compute is the one
        # expensive job (the tool runs in the WSL runtime, or Reuse hands back
        # the saved field); the rest are cheap. A proposal never overwrites a
        # value the user typed.
        OperationDescriptor('sizing.field.compute', 'Compute the size field',
                            'case', ImpactClass.EXPENSIVE_JOB,
                            artifact_contract=('sizing-field',),
                            summary='Run foammesh-sizefield on the prepared '
                                    'surfaces (or reuse the saved field) and '
                                    'propose sizes for the active route.'),
        # Plan 41 GN25e. The size-field tool is a file FoamMesh ships; this
        # finds it in the runtime, and the set-up copies it there on request.
        OperationDescriptor('sizing.tool.status', 'Size-field tool status',
                            'case', ImpactClass.READ,
                            summary='Where foammesh-sizefield is in the '
                                    'OpenFOAM 13 runtime and whether it is '
                                    'the shipped one.'),
        OperationDescriptor('sizing.tool.setup', 'Set up automatic sizing',
                            'case', ImpactClass.FILE_PRODUCING,
                            summary='Copy the shipped foammesh-sizefield '
                                    'into the home folder of the runtime user, check its '
                                    'SHA-256 and --version. No download, no '
                                    'administrator rights.'),
        OperationDescriptor('sizing.field.status', 'Size field status', 'case',
                            ImpactClass.READ),
        OperationDescriptor('sizing.proposals.get', 'Size field proposals',
                            'case', ImpactClass.READ),
        OperationDescriptor('sizing.proposals.apply',
                            'Apply size field proposals', 'case',
                            ImpactClass.REVERSIBLE_EDIT, reversible=True,
                            recovery='undo',
                            summary='Fill the empty or field-sourced controls '
                                    'with the proposals; never a typed value.'),
        OperationDescriptor('sizing.proposals.lock', 'Lock a size proposal',
                            'case', ImpactClass.FILE_PRODUCING,
                            artifact_contract=('sizing-proposals',),
                            summary='Pin one proposal so a re-derive keeps it.'),
        # Plan 41 GN25c. What the Automatic Sizing card shows beside the
        # proposals: the histogram, the estimate with its RAM, the thin
        # regions and split offers, the overlay arrays; the size conformity of
        # a mesh; and the opt-in Refine to field pass after castellation.
        OperationDescriptor('sizing.field.preview', 'Size field preview', 'case',
                            ImpactClass.READ,
                            summary='Histogram, estimate with RAM, thin '
                                    'regions, split offers and the arrays the '
                                    'viewport draws, from the computed field.'),
        OperationDescriptor('sizing.conformity', 'Size conformity', 'case',
                            ImpactClass.READ,
                            summary='Cell size over field size for every cell '
                                    'of the mesh; counts above 2 and below 0.5.'),
        OperationDescriptor('sizing.refine_to_field', 'Refine to field', 'case',
                            ImpactClass.EXPENSIVE_JOB,
                            capabilities=('refineMesh',),
                            artifact_contract=('mesh',),
                            summary='Run refineMesh on the cells larger than '
                                    '1.5 times the size field.'),
        OperationDescriptor('mesh.reconstruct', 'Gather the decomposed mesh', 'case',
                            ImpactClass.EXPENSIVE_JOB,
                            capabilities=('reconstructPar',),
                            artifact_contract=('mesh',)),
        # Plan 26 WP5.2/WP6.2. `surfaceFeatures` is a run-gated task whose
        # output nothing could list and nothing could draw, so `includedAngle`
        # -- the control that governs the whole extraction -- had no visible
        # effect at all.
        OperationDescriptor('mesh.feature_edges', 'List extracted feature edges',
                            'case', ImpactClass.READ),
        # Plan 26 WP6.4/WP6.5. The Display Control selector offered four
        # metrics against cell arrays nothing ever wrote, and checkMesh
        # reports a maximum -- which cannot distinguish one bad cell from
        # eight thousand. Computed here because Foundation v13's checkMesh has
        # no `-writeAllFields`; that flag is an ESI extension, measured absent
        # from the live utility's own help output.
        OperationDescriptor('quality.cell_fields', 'Compute per-cell quality fields',
                            'case', ImpactClass.READ),
        # Plan 26 WP6.1. `layer_coverage` was computed on every layer run and
        # read by nothing; only the warning list was consumed, and only for
        # patches below the 50% floor, so a patch that got its layers was
        # never reported at all.
        OperationDescriptor('mesh.layer_coverage', 'Read achieved layer coverage',
                            'case', ImpactClass.READ),
        # Plan 26 WP8. A NEW id: `quality.report` is already a READ that loads
        # the persisted checkMesh JSON, and `quality.report.export` is already
        # taken and .json/.csv-only. Only the document itself was absent.
        OperationDescriptor('quality.mesh_report', 'Write the mesh report', 'case',
                            ImpactClass.FILE_PRODUCING,
                            artifact_contract=('quality-report',)),
        OperationDescriptor('quality.report', 'Load quality report', 'case', ImpactClass.READ),
        OperationDescriptor('quality.failed_sets', 'List failed quality sets', 'case',
                            ImpactClass.READ),
        OperationDescriptor('quality.failed_set.select', 'Select a failed quality set', 'case',
                            ImpactClass.READ),
        # Plan 37 UF18: the check's written sets and surfaces, and their
        # geometry read in the mesh worker for the viewport's highlights.
        OperationDescriptor('quality.check_artifacts', 'List check outputs', 'case',
                            ImpactClass.READ),
        OperationDescriptor('quality.check_highlights', 'Read check highlights', 'case',
                            ImpactClass.READ),
        OperationDescriptor('quality.compare', 'Compare quality reports', 'case',
                            ImpactClass.READ),
        OperationDescriptor('quality.report.export', 'Export quality report', 'case',
                            ImpactClass.FILE_PRODUCING, artifact_contract=('quality-report',),
                            parameters_schema=_destination_schema(
                                'the report to write; ends with .json or .csv; '
                                + _NO_OVERWRITE)),
        # Plan 23 §8.6. FILE_PRODUCING because the waiver *is* the artifact:
        # an immutable record of an engineering acceptance decision, and the
        # only route to WAIVED.
        # Plan 23 §5. EXPENSIVE_JOB: it walks every boundary section against
        # the validation reference and is bounded by the diagnostic budget.
        OperationDescriptor('quality.resolution', 'Measure resolution adequacy',
                            'case', ImpactClass.EXPENSIVE_JOB,
                            artifact_contract=('quality-resolution',)),
        OperationDescriptor('quality.fidelity', 'Measure geometry fidelity',
                            'case', ImpactClass.EXPENSIVE_JOB,
                            artifact_contract=('quality-fidelity',)),
        OperationDescriptor('quality.waiver.record', 'Record a qualification waiver',
                            'case', ImpactClass.FILE_PRODUCING,
                            artifact_contract=('quality-waiver',)),
        # Plan 23 §9. Composes the three verdicts; produces summary.json,
        # which every engineering export is authorized against.
        OperationDescriptor('quality.summary', 'Compose the qualification summary',
                            'case', ImpactClass.FILE_PRODUCING,
                            artifact_contract=('quality-summary',)),
        OperationDescriptor('quality.summary.read', 'Load the qualification summary',
                            'case', ImpactClass.READ),
        # Plan 23 §9's parity rule. `quality.summary.read` published one of the
        # four qualification reports; the fidelity and resolution documents had
        # no reader, so the pages built to display them had nothing to ask for
        # and rendered empty (R31/R41/R68/R90/R103/R123/R160).
        OperationDescriptor('quality.evidence.read',
                            'Load a qualification report and its readout',
                            'case', ImpactClass.READ),
        OperationDescriptor('mesh.repair.preview', 'Preview mesh repair', 'case', ImpactClass.READ),
        OperationDescriptor('mesh.repair.recommendations', 'Recommend mesh repairs', 'case',
                            ImpactClass.READ),
        OperationDescriptor('mesh.repair', 'Repair the mesh', 'case', ImpactClass.MESH_MUTATION,
                            recovery='restore_point', artifact_contract=('mesh',)),
        OperationDescriptor('mesh.recovery.list', 'List recovery points', 'case', ImpactClass.READ),
        OperationDescriptor('mesh.restore', 'Restore a recovery point', 'case',
                            ImpactClass.MESH_MUTATION, recovery='restore_point'),
        OperationDescriptor('mesh.transform.rotate', 'Rotate the mesh', 'case',
                            ImpactClass.MESH_MUTATION, capabilities=('transformPoints',),
                            recovery='restore_point', artifact_contract=('mesh',)),
        OperationDescriptor('mesh.transform.translate', 'Translate the mesh', 'case',
                            ImpactClass.MESH_MUTATION, capabilities=('transformPoints',),
                            recovery='restore_point', artifact_contract=('mesh',)),
        OperationDescriptor('mesh.transform.scale', 'Scale the mesh', 'case',
                            ImpactClass.MESH_MUTATION, capabilities=('transformPoints',),
                            recovery='restore_point', artifact_contract=('mesh',)),
        OperationDescriptor('mesh.extrude', 'Extrude the mesh', 'case', ImpactClass.MESH_MUTATION,
                            capabilities=('extrudeMesh',), recovery='restore_point',
                            artifact_contract=('mesh',)),
    ]


#: DP-6566. What ``case.export.native`` does, said exactly.
NATIVE_EXPORT_SUMMARY = (
    "A raw copy: the case's 0, constant and system folders (and case.foam) "
    'are copied byte for byte into a new folder. No region split, no '
    'couples, no hand-off sidecar (constant/foammesh_handoff.json) and no '
    'ASCII conversion (a binary mesh is refused); an existing destination '
    'is refused and there is no overwrite. FoamFlow treats the copy as an '
    'ordinary OpenFOAM mesh. The Export page writes OpenFOAM with '
    'case.export.authored.')

#: DP-6563. ``case.export.authored`` as a client can send it.
_AUTHORED_EXPORT_SCHEMA = {
    'type': 'object', 'required': ['destination'],
    'properties': {
        'destination': {'type': 'string',
                        'description': 'the case folder to create; an existing '
                                       'one is refused unless overwrite'},
        'overwrite': _OVERWRITE,
        'options': {
            'type': 'object', 'required': ['model'],
            'description': '2-D extrusion; leave out for a 3-D mesh',
            'properties': {
                'model': {'type': 'string'},
                'thickness': {'type': 'number'},
                'point': {'type': 'array', 'items': {'type': 'number'}},
                'axis': {'type': 'array', 'items': {'type': 'number'}},
                'angle': {'type': 'number'}}},
        'boundaries': {
            'type': 'array',
            'description': 'with options, at least one '
                           '[region, source patch, exposed patch]; one for '
                           'each region of a mesh of several regions',
            'items': {'type': 'array', 'minItems': 3, 'maxItems': 3,
                      'items': {'type': 'string'}}}}}


#: FOAMCAD_HANDOFF_2 R16, DP-7036. ``case.export.foammesh`` takes the
#: extrusion the authored export takes; it updates the case's project file.
_FOAMMESH_EXPORT_SCHEMA = {
    'type': 'object',
    'properties': {
        'destination': {'type': 'string',
                        'description': 'only for a case folder with no '
                                       'project file: the project file '
                                       '(.foammesh) to make. Left out when '
                                       'the case has one, which is updated'},
        **{name: _AUTHORED_EXPORT_SCHEMA['properties'][name]
           for name in ('options', 'boundaries')}}}

FOAMMESH_EXPORT_SUMMARY = (
    'Updates the case\'s project file (.foammesh) with the mesh FoamFlow '
    'and SU2Flow read: the authored OpenFOAM mesh (or the SU2 mesh) with its '
    'manifest of regions, patches, surfaces, relations, zones and mesh '
    'details. No second file is written. It is what the Export page\'s '
    'Open in FoamFlow / Open in SU2Flow runs first (case.open_in_flow); the '
    'project file is not an export format. The file is left as it '
    'was when the final check of the exported mesh fails.')

#: DP-7039 (user, 2026-12-15). The Export page's Open in FoamFlow / SU2Flow.
_OPEN_IN_FLOW_SCHEMA = {
    'type': 'object',
    'properties': {
        'app': {'type': 'string', 'enum': ['foamflow', 'su2flow'],
                'description': 'left out, the target decides: SU2 opens in '
                               'SU2Flow, anything else in FoamFlow'},
        'program': {'type': 'string',
                    'description': 'the application\'s program '
                                   '(FoamFlow.exe, SU2Flow.cmd); left '
                                   'out, the one last used, the '
                                   'FOAMMESH_FOAMFLOW / FOAMMESH_SU2FLOW '
                                   'variable, the one Windows opens the '
                                   'file with, or an installed copy'},
        'check_only': {'type': 'boolean', 'default': False,
                       'description': 'answer the application and program a '
                                      'press would use, and do nothing'},
        **{name: _AUTHORED_EXPORT_SCHEMA['properties'][name]
           for name in ('options', 'boundaries')}}}

OPEN_IN_FLOW_SUMMARY = (
    'Open in FoamFlow (OpenFOAM target) or Open in SU2Flow (SU2 target) on '
    'the Export page: the project file (.foammesh) is updated with the mesh '
    'the application reads, with the same gates and final check as '
    'case.export.foammesh, saved whole, and the application is started with '
    'it. Answers app, app_name, program, project_file, pid, opened_by '
    '(program, or host inside Erevnaa.ai: the file is sent to it and it '
    'opens the application itself; sent is then true, opened false, program '
    'empty and pid null, and what it refuses is refused here with its '
    'sentence and host_code) and the hand-off. A program '
    'that closes at once is refused (flow_launch_failed, exit_code). '
    'With no program known it is refused (flow_program_not_found); give '
    'program, which is then remembered. check_only answers app, app_name and '
    'program and does nothing.')


def _import_export_operations() -> list[OperationDescriptor]:
    return [
        OperationDescriptor('mesh.import.native', 'Import a native mesh', 'case',
                            ImpactClass.MESH_MUTATION, recovery='restore_point',
                            artifact_contract=('mesh',)),
        # Plan 54 Addendum A (AA3). File → Import → Mesh… →
        # FoamMesh hand-off (.foammesh).
        OperationDescriptor('mesh.import.foammesh', 'Import a FoamMesh hand-off',
                            'case', ImpactClass.MESH_MUTATION,
                            recovery='restore_point', artifact_contract=('mesh',),
                            summary='Bring the OpenFOAM mesh of a .foammesh '
                                    'hand-off (Export → FoamMesh file) into the '
                                    'case, as Import native mesh does for an '
                                    'exported OpenFOAM folder: every mesh file '
                                    'is checked against the manifest, and a '
                                    'restore point is kept. An SU2 hand-off and '
                                    'a project file are refused with the reason. '
                                    'Answers the import and handoff {source, '
                                    'target, schema_version, route}.',
                            parameters_schema={
                                'type': 'object',
                                'properties': {'source': {
                                    'type': 'string',
                                    'description': 'the .foammesh hand-off'}},
                                'required': ['source']}),
        OperationDescriptor('mesh.import.converter', 'Import via converter', 'case',
                            ImpactClass.MESH_MUTATION, recovery='restore_point',
                            artifact_contract=('mesh',)),
        # Plan 33 W-P. No artifact contract, because listing is not
        # producing: `_export_entries` reads the format registry and censuses
        # `constant/polyMesh`, and writes nothing anywhere. The contract it
        # used to carry made it a MUTATION, which `DesktopFacadeClient.query`
        # refuses -- so the Export step's synchronous read raised on every
        # call and the step fell back to a one-item list. The rule the
        # contract encodes is untouched: every writer below still carries it.
        OperationDescriptor('case.export.entries',
                            'List export formats for this case', 'case',
                            ImpactClass.READ),
        # DP-6566. API only: no GUI control uses it (the Export page's
        # OpenFOAM is ``case.export.authored``). Its summary says what it is.
        OperationDescriptor('case.export.native', 'Export native case', 'case',
                            ImpactClass.FILE_PRODUCING, artifact_contract=('export',),
                            summary=NATIVE_EXPORT_SUMMARY,
                            parameters_schema=_destination_schema(
                                'the folder to create; ' + _NO_OVERWRITE)),
        OperationDescriptor('case.export.vtk', 'Export VTK', 'case', ImpactClass.FILE_PRODUCING,
                            artifact_contract=('export',),
                            parameters_schema=_dataset_export_schema('VTK', '.vtu')),
        OperationDescriptor('case.export.cgns', 'Export CGNS', 'case', ImpactClass.FILE_PRODUCING,
                            artifact_contract=('export',),
                            parameters_schema=_dataset_export_schema('CGNS', '.cgns')),
        OperationDescriptor('case.export.gmsh', 'Export Gmsh', 'case', ImpactClass.FILE_PRODUCING,
                            artifact_contract=('export',),
                            parameters_schema=_dataset_export_schema('Gmsh', '.msh')),
        OperationDescriptor('case.export.su2', 'Export SU2', 'case', ImpactClass.FILE_PRODUCING,
                            artifact_contract=('export',),
                            parameters_schema=_destination_schema(
                                'the SU2 file to write (.su2)', overwrite=_OVERWRITE)),
        # Plan 31 FC-F. Written by converting the accepted Gmsh run's own
        # mesh, so they produce a file at a destination exactly as the other
        # single-file writers do.
        OperationDescriptor('case.export.med', 'Export MED', 'case', ImpactClass.FILE_PRODUCING,
                            artifact_contract=('export',),
                            parameters_schema=_dataset_export_schema('MED', '.med')),
        OperationDescriptor('case.export.unv', 'Export UNV', 'case', ImpactClass.FILE_PRODUCING,
                            artifact_contract=('export',),
                            parameters_schema=_dataset_export_schema('UNV', '.unv')),
        OperationDescriptor('case.export.fluent', 'Export Fluent', 'case', ImpactClass.FILE_PRODUCING,
                            capabilities=('foamMeshToFluent',), artifact_contract=('export',),
                            parameters_schema=_destination_schema(
                                'the Fluent file to write (.msh); ' + _NO_OVERWRITE
                                + '. Without it the file goes to the exports folder '
                                'of the project file, or, for a case folder, to its '
                                'fluentInterface folder', required=False)),
        OperationDescriptor('case.export.format_convert', 'Convert case format', 'case',
                            ImpactClass.FILE_PRODUCING,
                            capabilities=('foamFormatConvert',),
                            artifact_contract=('export',),
                            parameters_schema={'type': 'object', 'required': ['write_format'],
                                               'properties': {
                                'write_format': {'type': 'string',
                                                 'enum': ['ascii', 'binary']},
                                'compression': {'type': 'boolean', 'default': False},
                                'commit_settings': {'type': 'boolean',
                                                    'default': False}}}),
        OperationDescriptor('case.export.authored', 'Export authored OpenFOAM mesh', 'case',
                            ImpactClass.FILE_PRODUCING,
                            capabilities=('splitMeshRegions', 'createZones',
                                          'createPatch', 'extrudeMesh',
                                          'collapseEdges', 'reconstructPar',
                                          'mpirun'),
                            artifact_contract=('export',),
                            parameters_schema=_AUTHORED_EXPORT_SCHEMA),
        OperationDescriptor('case.export.foammesh', 'Export FoamMesh file', 'case',
                            ImpactClass.FILE_PRODUCING,
                            capabilities=('splitMeshRegions', 'createZones',
                                          'createPatch', 'extrudeMesh',
                                          'collapseEdges', 'reconstructPar',
                                          'mpirun'),
                            artifact_contract=('export',),
                            summary=FOAMMESH_EXPORT_SUMMARY,
                            parameters_schema=_FOAMMESH_EXPORT_SCHEMA),
        OperationDescriptor('case.open_in_flow', 'Open in FoamFlow / SU2Flow',
                            'case', ImpactClass.FILE_PRODUCING,
                            capabilities=('splitMeshRegions', 'createZones',
                                          'createPatch', 'extrudeMesh',
                                          'collapseEdges', 'reconstructPar',
                                          'mpirun'),
                            artifact_contract=('export',),
                            summary=OPEN_IN_FLOW_SUMMARY,
                            parameters_schema=_OPEN_IN_FLOW_SCHEMA),
    ]


def _presentation_operations(presentation_ids) -> list[OperationDescriptor]:
    # DP-224. The label a presentation operation is listed under
    # is a name on a screen, so the one rule spells it.
    # Plan 48 PA1: the catalogue text says what each one does and takes.
    from .presentation import PRESENTATION_SUMMARIES
    return [OperationDescriptor(operation, humanise_option(operation.rsplit('.', 1)[-1]),
                                'presentation', ImpactClass.READ, result_type='presentation_state',
                                summary=PRESENTATION_SUMMARIES.get(operation, ''))
            for operation in presentation_ids]


def build_operation_registry(field_json_schema: dict, collection_ids,
                             presentation_ids=()) -> OperationRegistry:
    registry = OperationRegistry()
    core = [
        OperationDescriptor(
            'configuration.patch', 'Patch configuration fields', 'case',
            ImpactClass.REVERSIBLE_EDIT, reversible=True, recovery='undo',
            summary='Batch-edit scalar configuration fields by semantic ID.',
            parameters_schema={'type': 'object', 'properties': {
                'patch': field_json_schema}}),
        OperationDescriptor(
            'configuration.dry_run', 'Dry-run a configuration patch', 'case',
            ImpactClass.READ, result_type='dry_run_report',
            summary='Validate a patch and return the before/after diff without mutating.'),
        OperationDescriptor(
            'configuration.commit_working_copy', 'Commit a GUI working copy', 'case',
            ImpactClass.REVERSIBLE_EDIT, reversible=True, recovery='undo',
            summary='In-process desktop GUI commits an edited working copy through '
                    'the facade dispatcher (not reachable over the local API).'),
        OperationDescriptor(
            'history.undo', 'Undo the latest change set', 'case',
            ImpactClass.REVERSIBLE_EDIT, reversible=True, recovery='undo',
            summary='Undo of the Edit menu: takes back the last step of the case, '
                    'whoever made it. expected_revision refuses it when the '
                    'case has changed since. history.revert_change_set takes '
                    'back only a change set that is named.'),
        OperationDescriptor(
            'history.redo', 'Redo the last undone change set', 'case',
            ImpactClass.REVERSIBLE_EDIT, reversible=True, recovery='undo'),
        OperationDescriptor(
            'history.revert_change_set', 'Revert the latest change set', 'case',
            ImpactClass.REVERSIBLE_EDIT, reversible=True, recovery='undo',
            summary='Revert only the latest reversible authored change set.'),
        OperationDescriptor(
            'artifact.report.generate', 'Generate a report artifact', 'case',
            ImpactClass.FILE_PRODUCING, artifact_contract=('report',),
            recovery='none', result_type='artifact_result'),
        OperationDescriptor(
            'job.test.start', 'Start a deterministic test job', 'case',
            ImpactClass.EXPENSIVE_JOB, recovery='none', result_type='job_result',
            timeout_seconds=300),
        OperationDescriptor(
            'job.cancel', 'Cancel a running job', 'case', ImpactClass.READ,
            result_type='job_result'),
        # Plan 30 WP-08 (F-09). Every progress surface offers Cancel, and none
        # of them knows a job id: the run they are showing was started as one
        # facade command whose job ids live inside it. This stops whatever
        # this case is running -- snappy's WSL process group and the Gmsh
        # runner alike, because both reach the machine through the one
        # ``JobManager`` that owns their process groups.
        OperationDescriptor(
            'job.cancel_active', 'Cancel whatever this case is running',
            'case', ImpactClass.READ, result_type='job_result',
            summary='Stop every job running for this case, including the '
                    'engine process group of a meshing stage.'),
        OperationDescriptor(
            'application.settings.patch', 'Patch application settings', 'application',
            ImpactClass.REVERSIBLE_EDIT, reversible=True,
            summary='Edit per-user application preferences, independent of any '
                    'case: values is {setting: value}, null for the default. '
                    'Every value is checked before any is stored, and the '
                    'open window follows. The answer names in '
                    'used_at_next_start the settings read only when FoamMesh '
                    'starts, and in session_only the keys FoamMesh has no '
                    'setting for; they are kept until it closes.'),
    ]
    for descriptor in core:
        registry.register(descriptor)
    for descriptor in _collection_operations(collection_ids):
        registry.register(descriptor)
    for descriptor in (_lifecycle_operations() + _geometry_operations()
                       + _workflow_operations() + _mesh_operations()
                       + _import_export_operations()
                       + _presentation_operations(presentation_ids)):
        registry.register(descriptor)
    # Plan 48 seam: routes declared in core/facade/plan48/<package>_routes.py.
    from .plan48 import discover_descriptors
    for descriptor in discover_descriptors():
        registry.register(descriptor)
    # DP-9555. What a handler does not show is written down.
    from .operation_schemas import written
    for descriptor in registry.descriptors():
        registry.register(written(descriptor))
    return registry
