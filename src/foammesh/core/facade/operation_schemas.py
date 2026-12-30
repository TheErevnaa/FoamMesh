"""The parameters of the operations whose handler does not show them (DP-9555).

``parameter_inference`` reads the keys out of a handler. It sees none that a
helper reads, and a presentation operation has no handler in the registry, so
these were published as if they took nothing. They are written down here. An
operation that really takes nothing says so (``NOTHING``), so that the two can
be told apart.
"""
from __future__ import annotations

from dataclasses import replace

from . import presentation as p

BOOL = {'type': 'boolean'}
TEXT = {'type': 'string'}
WHOLE = {'type': 'integer'}
NUMBER = {'type': 'number'}
POINT = {'type': 'array', 'items': NUMBER, 'minItems': 3, 'maxItems': 3}
TEXTS = {'type': 'array', 'items': TEXT}
SECONDS = {'type': 'number', 'minimum': 0,
           'description': 'the longest it may run; 0 is no limit'}


def _one_of(values) -> dict:
    return {'type': 'string', 'enum': list(values)}


def _between(low, high) -> dict:
    return {'type': 'number', 'minimum': low, 'maximum': high}


def _takes(required=(), **properties) -> dict:
    schema = {'type': 'object', 'properties': properties}
    if required:
        schema['required'] = list(required)
    return schema


def _switch(name='visible') -> dict:
    return _takes(**{name: {**BOOL, 'description': 'left out: flip it'}})


_ENTITY = {**TEXT, 'description': 'the row id of a surface or volume'}


def _elements() -> dict:
    options = {
        **{name: BOOL for name in p.ELEMENT_FLAGS},
        **{name: _between(*limits)
           for name, limits in p.ELEMENT_NUMBERS.items()},
        **{name: TEXT for name in p.ELEMENT_CHOICES},
        'node_style': _one_of(p.NODE_STYLES),
        'light_lines': {'description': '0, 1, 2 or the words of the box'},
        'cell_types': {'type': 'object', 'additionalProperties': BOOL}}
    return _takes(visible=BOOL, options={
        'type': 'object', 'properties': options})


def _snapshot() -> dict:
    from foammesh.core import snapshot
    return _takes(
        name={**TEXT, 'description': 'a plain file name'},
        format=_one_of(snapshot.FORMATS),
        scale={'enum': list(snapshot.SCALES)},
        includes={'type': 'object', 'properties': {
            name: BOOL for name in snapshot.INCLUDES}},
        font=_one_of(p.SNAPSHOT_FONTS),
        text_size=_one_of(p.SNAPSHOT_TEXT_SIZES))


def _section() -> dict:
    from foammesh.core.section.modes import SectionMode
    plane = {'type': 'integer', 'minimum': 0}
    return _takes(
        enabled=BOOL, mode=_one_of(member.value for member in SectionMode),
        origin=POINT, normal=POINT, flip=BOOL, lock=BOOL,
        handle_visible=BOOL, plane_enabled=BOOL, sheet_visible=BOOL,
        combine=_one_of(p.SECTION_COMBINE),
        cell_rule=_one_of(p.SECTION_CELL_RULES),
        drag_axis=_one_of(p.SECTION_DRAG_AXES),
        step_choice=_one_of(p.SECTION_STEP_CHOICES),
        step={'description': 'the typed step, as text or a number'},
        colour_scale=_one_of(p.SECTION_COLOUR_SCALES),
        keep=_one_of(p.SECTION_KEEPS), plane=plane,
        solo={'type': ['integer', 'null'], 'minimum': 0},
        sheet_opacity=_between(0, 0.5),
        nudge={'type': 'object', 'required': ['direction'], 'properties': {
            'direction': {'enum': [1, -1]}, 'fine': BOOL,
            'times': {'type': 'integer', 'minimum': 1, 'maximum': 1000}}},
        rescale={'enum': [True]},
        compare={'type': 'object', 'properties': {
            'stages': TEXTS, 'action': _one_of(p.SECTION_COMPARE_ACTIONS)}},
        planes={'type': 'object', 'required': ['action'], 'properties': {
            'action': _one_of(p.SECTION_PLANE_ACTIONS), 'name': TEXT,
            'plane': {**plane, 'description': 'left out: the active plane'}}},
        saved={'type': 'object', 'required': ['action'], 'properties': {
            'action': _one_of(p.SECTION_SAVED_ACTIONS), 'name': TEXT}},
        freeze=BOOL, clip_curves=BOOL, live=BOOL,
        load=_one_of(p.SECTION_LOADS))


def _presentation() -> dict:
    return {
        'presentation.background': _takes(top=TEXT, bottom=TEXT, reset=BOOL),
        'presentation.color': _takes(('entity_id', 'color'),
                                     entity_id=_ENTITY, color=TEXT),
        'presentation.colour_mesh_by': _takes(('key',), key=TEXT),
        'presentation.colour_scale': _takes(
            scale=_one_of(p.COLOUR_SCALES), reverse=BOOL, legend=BOOL,
            bands={'type': 'integer', 'minimum': 0,
                   'maximum': p.COLOUR_BANDS[1],
                   'description': '0 is smooth, else 2 or more'},
            range=_one_of(p.COLOUR_RANGES),
            action=_one_of(p.COLOUR_SCALE_ACTIONS)),
        'presentation.deviation': _switch(),
        'presentation.deviation.settings': _takes(
            tolerance_mm=_between(0, 1.0e6),
            scale_mm={**_between(0, 1.0e6), 'description': '0 is automatic'},
            surfaces={'type': 'object', 'additionalProperties': BOOL}),
        'presentation.display_mode': _takes(
            ('entity_ids', 'mode'), entity_ids=TEXTS,
            mode=_one_of(p.DISPLAY_MODES)),
        'presentation.elements': _elements(),
        'presentation.explode': _takes(('factor',), factor=_between(0, 1)),
        'presentation.failed_cells': _takes(
            visible=BOOL, set={**TEXT, 'description':
                               'the name of a failed-cell set'}),
        'presentation.feature_edges': _switch(),
        'presentation.isolate': _takes(entity_ids={
            **TEXTS, 'description': 'left out: what is selected'}),
        'presentation.measurement': _takes(start=POINT, end=POINT),
        'presentation.mesh_lines': _takes(
            opacity=_between(0, 1), color=TEXT,
            width=_between(*p.MESH_LINE_WIDTH)),
        'presentation.opacity': _takes(
            ('entity_id', 'opacity'), entity_id=_ENTITY,
            opacity=_between(0, 1)),
        'presentation.preview_notice': _takes(
            action=_one_of(p.PresentationOperations.PREVIEW_NOTICE_ACTIONS),
            confirm=BOOL),
        'presentation.quality.fly_to': _takes(
            row=WHOLE, tag=WHOLE, failed_cells=BOOL),
        'presentation.quality.inspect': _takes(('tag',), tag=WHOLE),
        'presentation.quality.pick': _takes(('enabled',), enabled=BOOL),
        'presentation.quality.ranking': _takes(
            metric=TEXT, count={'type': 'integer', 'minimum': 1},
            patch=TEXT),
        'presentation.section': _section(),
        'presentation.captures': _takes(
            action=_one_of(p.CAPTURE_ACTIONS), confirm=BOOL,
            image={**TEXT, 'description': 'the file name in the list'}),
        'presentation.select': _takes(entity_ids=TEXTS),
        'presentation.snapshot': _snapshot(),
        'presentation.surface_opacity': _takes(opacity=_between(0, 1)),
        'presentation.view.align_axis': _takes(
            axis=_one_of(p.STANDARD_AXES)),
        'presentation.view.axis': _takes(axis=_one_of(p.STANDARD_AXES)),
        'presentation.view.cube_axis': _switch(),
        'presentation.view.mode': _takes(('mode',),
                                         mode=_one_of(p.VIEW_MODES)),
        'presentation.view.named': _takes(
            action=_one_of(p.NAMED_VIEW_ACTIONS), name=TEXT),
        'presentation.view.origin_axes': _switch(),
        'presentation.view.perspective': _switch('enabled'),
        'presentation.view.roll': _takes(degrees=NUMBER),
        'presentation.view.rotation_center': _takes(point={
            **POINT, 'description': 'left out: the middle of the geometry'}),
        'presentation.view.ruler': _switch(),
        'presentation.visibility': _takes(('entity_id',), entity_id=_ENTITY,
                                          visible=BOOL, cut=BOOL),
        'presentation.worst_cells': _takes(
            visible=BOOL, read=BOOL, metric=TEXT,
            mode=_one_of(p.WORST_MODES),
            count={'type': 'integer', 'minimum': 1},
            limit={'type': ['number', 'null']},
            limit_from=_one_of(('mesher', 'check')), beyond=BOOL,
            patch=TEXT),
    }


_TRANSFORM = {'pivot': {**POINT, 'description': 'the point that stays'},
              'transform_fields': {**BOOL, 'description':
                                   'turn the vector fields too'},
              'timeout_seconds': SECONDS}
_CHECK = {'write_sets': BOOL, 'set_format': TEXT, 'extended_checks': BOOL,
          'timeout_seconds': SECONDS}
_PREVIEW = {**BOOL, 'description': 'true: check the shape and draw it in the '
                                   'viewport, and store nothing; without '
                                   'fields, take that drawing away'}
_ENGINE = _one_of(('snappy', 'gmsh'))
_STEPS = _takes(steps={'type': 'integer', 'minimum': 1,
                       'description': 'how many entries; left out: one'})

WRITTEN = {
    **_presentation(),
    'application.settings.patch': _takes(
        ('values',), values={'type': 'object'},
        expected_settings_revision=WHOLE),
    'case.open': _takes(('path',), path=TEXT, leftover=_one_of(
        ('recover', 'discard')), read_only=BOOL, take_over=BOOL),
    'case.close': _takes(save=BOOL, cancel_run=BOOL),
    # DP-9559. The rules of the fields are of the collection geometry.items.
    'geometry.primitive.create': _takes(fields={'type': 'object'},
                                        preview=_PREVIEW),
    'geometry.edit': _takes(entity_id=TEXT, fields={'type': 'object'},
                            preview=_PREVIEW),
    'geometry.prepared.discard': _takes(engine_id=_ENGINE, task_id=TEXT),
    'history.undo': _STEPS,
    'history.redo': _STEPS,
    'mesh.canonical.info': _takes(('artifact_id',), artifact_id=TEXT),
    'mesh.check': _takes(**_CHECK),
    'mesh.gmsh.run': _takes(timeout_seconds=SECONDS),
    'mesh.reconstruct': _takes(timeout_seconds=SECONDS),
    'mesh.transform.rotate': _takes(
        ('vector', 'angle_degrees'),
        vector={**POINT, 'description': 'the axis of the turn'},
        angle_degrees=NUMBER, **_TRANSFORM),
    'mesh.transform.scale': _takes(
        ('vector',), vector={**POINT, 'description':
                             'the factor along x, y and z'}, **_TRANSFORM),
    'mesh.transform.translate': _takes(
        ('vector',), vector={**POINT, 'description':
                             'the distance along x, y and z'}, **_TRANSFORM),
    'mesh.workflow.task_state': _takes(engine_id=_ENGINE, task_id=TEXT),
    'mesh.workflow.undo_unlock': _takes(engine_id=_ENGINE, task_id=TEXT),
    'quality.su2_readiness': _takes(**_CHECK),
    'sizing.refine_to_field': _takes(timeout_seconds=SECONDS),
    'workflow.run_pipeline': _takes(
        mode=_one_of(('auto', 'serial', 'parallel')),
        cores={'type': 'integer', 'minimum': 0,
               'description': '0 is the number of the case'},
        resume={**BOOL, 'description': 'go on from the last finished stage'},
        allow_region_clash=BOOL, timeout_seconds=SECONDS),
}

SUMMARIES = {
    'mesh.transform.rotate': 'Turn the mesh by angle_degrees about the axis '
                             'vector, through pivot.',
    'mesh.transform.scale': 'Scale the mesh by the factors vector [x, y, z], '
                            'about pivot.',
    'mesh.transform.translate': 'Move the mesh by vector [x, y, z].',
    'workflow.run_pipeline': 'Mesh the case with the mesher it chose, from '
                             'its geometry to the finished mesh, in one run. '
                             'mode and cores left out: as the case is set.',
    'history.redo': 'Do again what the last undo took back.',
}

#: They read no parameter; one that is sent is refused.
NOTHING = frozenset("""
    presentation.deviation.read presentation.reset_inspection
    presentation.show_all presentation.view.back presentation.view.fit
    presentation.view.fit_selection presentation.view.forward
    job.cancel_active case.classify case.clean.preview client_shell.terminal
    geometry.fluid_seed.suggest geometry.fluid_regions.seeds
    geometry.patches.list quality.tolerance.get geometry.prepare.cancel
    geometry.prepared.current mesh.engine.list mesh.target_solver.get
    mesh.gmsh.runs mesh.runs mesh.workflow.undo_unlock_preview
    workflow.status workflow.start_authored workflow.return_to_external
    workflow.effective_dictionaries sizing.tool.status sizing.tool.setup
    sizing.field.status sizing.field.preview sizing.conformity
    quality.cell_fields mesh.layer_coverage quality.check_highlights
    quality.resolution quality.fidelity quality.summary quality.summary.read
    mesh.repair.preview mesh.repair.recommendations mesh.recovery.list
    case.export.entries quality.selections.list
    gmsh.geometry.reimport_report gmsh.reader.formats gmsh.image.formats
    gmsh.movie.status gmsh.tools.state results.quality results.deviation
    results.layer_coverage gmsh.model.clear gmsh.watch.stop gmsh.watch.status
    gmsh.build.setup gmsh.build.disable gmsh.cvt.catalogue gmsh.cvt.undo
    gmsh.cvt.status gmsh.options.startup_defaults gmsh.display.options
    gmsh.execution.page_controls gmsh.geometry.kernel gmsh.geometry.steps
    gmsh.geometry.checkpoints gmsh.mesh.actions gmsh.mesh.order
    gmsh.fields.catalogue gmsh.plugins.views gmsh.entity_controls.catalogue
    gmsh.entity_controls.state gmsh.entities.state gmsh.entities.show_model
    gmsh.entities.model gmsh.entities.coherence gmsh.selections.list
    gmsh.mesh.state gmsh.mesh.timeline gmsh.structure.catalogue
    gmsh.compute.preflight gmsh.mesh.show_session gmsh.global_sizing.notes
    gmsh.geometry.show_model gmsh.geometry.patch_roles window.run_panel
    window.save window.save_as.cancel window.project
    snappy.exclude_points.findings mesh.cells.state
    geometry.surface_intent.capability_table
""".split())


def written(descriptor):
    """*descriptor* with what is written here, where it said nothing."""
    changed = {}
    name = descriptor.operation
    if not descriptor.parameters_schema:
        if name in WRITTEN:
            changed['parameters_schema'] = WRITTEN[name]
        elif name in NOTHING:
            changed['parameters_schema'] = {
                'type': 'object', 'properties': {},
                'additionalProperties': False}
    if not descriptor.summary and name in SUMMARIES:
        changed['summary'] = SUMMARIES[name]
    return replace(descriptor, **changed) if changed else descriptor
