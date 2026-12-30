"""The resident session's side of the shared stages (Plan 48 RR, DP-4009).

The batch runner (``runner_v1.GmshRun``) and the resident session apply the
farfield, the explicit healing pass, the scopes, the curve and volume
controls, the structuring options, the boundary layers, the periodic pairs,
the recombination marks and automatic structuring with the *same* functions:
the mixins of :class:`stages.StageRun`. This class is how the session reaches
them. It holds one ``StageRun`` -- the run state the batch runner holds for a
whole job -- on the session's own model, and plays its stage methods when the
controller asks, in the order ``GmshRun.execute`` plays them.

A stage that changes the model cannot be taken back, so the controller does
not play one twice: a changed input is a re-import (``stage_import`` starts a
new run on an empty model), exactly as an entity control already is.
"""
from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path

#: Stage name -> the ``StageRun`` methods it plays, in the batch order. The
#: names are the controller's; the methods are the batch runner's own.
STAGE_CALLS = {
    # DP-8364: round the model as built, as the run cuts it
    'outer_domain': ('domain_round_build',),
    'structuring_options': ('apply_structuring_options',),
    'curve_controls': ('apply_curve_controls',),
    # DP-8109: a volume left out leaves the lists of the fields with it
    'volume_controls': ('apply_volume_controls', 'carry_fields'),
    'boundary_surfaces': ('record_boundary_surfaces',),
    'layers': ('apply_boundary_layers', 'carry_over_layers'),
    'periodic': ('apply_periodic',),
    'groups': ('tag_physical_groups',),
    'recombination': ('apply_recombination',),
    'automatic_structuring': ('apply_automatic_structuring',),
}

#: ``GmshRun.execute`` order of the stages above, for a caller that plays more
#: than one at once.
BATCH_ORDER = ('outer_domain', 'structuring_options', 'curve_controls',
               'volume_controls', 'boundary_surfaces', 'layers', 'periodic',
               'groups', 'recombination', 'automatic_structuring')

#: DP-8906. The stages of a mesh: a model that is only faces is shown, picked
#: from and built on, and refused here, as the batch run refuses it.
VOLUME_STAGES = frozenset(BATCH_ORDER[BATCH_ORDER.index('layers'):])

TESSELLATED = ('.stl', '.obj', '.ply')

#: Logged operations that make or change a mesh. A rewind (``stage_unapply``)
#: drops the ones logged after the first stage it takes back: they meshed a
#: model those stages had changed, and the next generate meshes again.
_MESH_OPS = ('mesh.generate', 'session.regularize', 'session.remove_elements',
             'session.delete_entity_mesh', 'session.reclassify_subset',
             'session.quad_layout', 'session.cvt_apply')


def _stage_names(entry) -> list:
    args = entry.get('args') or []
    if args:
        return list(args[0] or ())
    return list((entry.get('kwargs') or {}).get('names') or ())


def _with_stage_names(entry, names) -> dict:
    if entry.get('args'):
        return dict(entry, args=[list(names), *entry['args'][1:]])
    return dict(entry, kwargs=dict(entry.get('kwargs') or {},
                                   names=list(names)))


class SessionStageOperations:
    """``Session`` operations that play the shared stage functions.

    A base of ``Session`` like the eight ``Session*Mixin`` classes, but named
    without the suffix: the seam test counts those eight by it.
    """

    _stage_run = None
    #: DP-8057. What follows the build of a model nothing was imported into,
    #: and the surfaces and volumes that model had after the last step.
    _build_run = None
    _build_run_on: tuple = ()
    #: DP-8164. Whether ``_stage_run`` is of such a model.
    _stage_adopted = False
    _stage_background: list = []
    _stage_applied: list = []
    #: DP-8025. What the last pass failed with, and the attempts so far.
    _layer_failure = None
    _layer_ladder = _stall_ladder = None
    _layer_tries = 0
    #: DP-8108. The model holds the facets of the file, not meshed yet.
    _unmeshed_facets = False
    #: The line of the log at which the one 2D pass on them since then began,
    #: while its surface mesh is as it left it (DP-8263); else ``None``.
    _surface_as_made = None
    #: DP-8326. The curves and surfaces that lost elements by hand since they
    #: were last meshed.
    _holed: frozenset = frozenset()
    #: DP-8549. The CAD as it was before the layers were grown (a BREP), and
    #: what the model was once they were (``reference.shape``).
    _layer_cad = None
    _layer_shape: tuple = ()
    #: DP-8451. The elements were split since the edges were meshed.
    _elements_split = False

    def _stage_new(self, job):
        from . import NullReporter, StageRun

        run = StageRun()
        run.init_stage_state(job, NullReporter())
        run.gmsh = self.gmsh
        return run

    def _shapes(self) -> tuple:
        return tuple(self.gmsh.model.getEntities(dim) for dim in (2, 3))

    def _build_follower(self):
        """The run whose names follow a build step; ``None`` on a model that
        a file or a script made."""
        shapes = self._shapes()
        if self._stage_adopted and not any(shapes):
            # the model was emptied, and with it what this run followed
            self._stage_run, self._stage_adopted = None, False
        if self._stage_run is not None:
            return self._stage_run
        if not any(shapes):
            self._build_run = self._stage_new({'intent': {}})
        elif shapes != self._build_run_on:
            self._build_run = None
        return self._build_run

    @staticmethod
    def _runner():
        try:
            import runner_v1
        except ImportError:
            sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
            import runner_v1
        return runner_v1

    def _fitting_run(self):
        """DP-8025. The stage run as the batch runner's own class, which can
        read whether the layers it grew fit; ``None`` where it grew none."""
        from . import StageRun

        run = self._stage_run
        if not isinstance(run, StageRun) \
                or not getattr(run, 'layer_columns', None):
            return None
        fitting = object.__new__(self._runner().GmshRun)
        fitting.__dict__ = run.__dict__
        return fitting

    def layer_check(self, **_):
        """DP-8532. Raise what a run refuses once the volume is meshed and
        optimised: layers that did not land, did not grow, or met."""
        self._layer_failure = None
        fitting = self._fitting_run()
        if fitting is None:
            return
        try:
            fitting.refuse_layers_as_grown()
        except Exception as error:
            self._layer_failure = error
            raise

    def mend_poor_cells(self, **_):
        """DP-9210. As the batch run after its last optimiser: the few cells
        that would make the mesh Poor are repaired. What was done, or ``{}``.
        """
        from . import poor_cells
        run = self._stage_run
        if run is None or not poor_cells.wanted(run.intent):
            return {}
        return poor_cells.repair(self.gmsh, poor_cells.asked_heights(run))

    @contextmanager
    def _surface_algorithm_of_retry(self):
        """DP-8532. One pass with the surface algorithm of a retry (DP-484).
        It is in the run's intent only: the option stays as it was set."""
        fitting = self._fitting_run()
        algorithms = (fitting.intent.get('algorithms') or {}
                      ) if fitting is not None else {}
        if 'layerSurfaceCode' in algorithms:
            fitting.apply_layer_surface_algorithm(algorithms)
        if 'requestedSurfaceCode' not in algorithms:
            yield
            return
        option = self.gmsh.option
        asked = option.getNumber('Mesh.Algorithm')
        option.setNumber('Mesh.Algorithm', int(algorithms['surfaceCode']))
        try:
            yield
        finally:
            option.setNumber('Mesh.Algorithm', asked)

    def layer_refit(self, first=True, **_):
        """DP-8025. After a pass failed: what of the job's intent (``layers``,
        ``algorithms``) to import the model with again, as the batch run's
        next attempt has it, and the ``notes`` it would leave.

        ``{}`` when no other layer would answer the failure, and
        ``{'refused': why}`` when all were tried. *first*: the pass was made
        with the layers as they are asked for.
        """
        failure, self._layer_failure = self._layer_failure, None
        fitting = self._fitting_run()
        if failure is None or fitting is None:
            return {}
        runner = self._runner()
        if first or self._layer_ladder is None:
            self._layer_ladder = runner.LayerFitLadder(self._stage_run.job)
            self._stall_ladder = runner.StallLadder(self._stage_run.job)
            self._layer_tries = 0
        ladder, stall = self._layer_ladder, self._stall_ladder
        self._layer_tries += 1
        if not isinstance(failure, runner.MeshFailure):
            # DP-8532: named as the run names it, which reads more of Gmsh's
            # words for a crossing than the ladder does.
            try:
                crossing = fitting.read_surface_crossings(failure)
            except Exception:                            # noqa: BLE001
                crossing = None             # Gmsh's words are left to read
            failure = crossing or runner.MeshFailure(
                f'Gmsh could not mesh the volume: {failure}')
        try:
            job = ladder.after(failure)
            refusal = ladder.refusal() if job is None else None
            notes = [stall.note, ladder.note]
        except runner.LayerLanding as landing:
            job, refusal = runner.layerless_job(stall.job), None
            notes = [runner.landing_note(landing)]
        except runner.LayerCollision as collision:
            if not collision.stalled:
                return {}
            job = stall.after(collision)
            refusal = stall.refusal() if job is None else None
            notes = [stall.note]
            if job is not None:             # from the full height again
                self._layer_ladder = runner.LayerFitLadder(job)
        except runner.MeshFailure:
            return {}
        if job is None or self._layer_tries >= runner.RUN_ATTEMPT_CAP:
            from .thin_faces import failure_words

            return {'refused': failure_words(                # DP-8167
                self._stage_run, None, str(refusal or failure))}
        return {'layers': job['intent']['layers'],
                'algorithms': job['intent'].get('algorithms') or {},
                'notes': [note for note in notes if note]}

    def _stage_new_tessellated(self, job):
        """The run a surface-mesh source takes: the batch runner's own class,
        because the classification, the shell topology and the entity identity
        of an STL/OBJ/PLY (``import_tessellated``) live there (DP-5000)."""
        from . import NullReporter

        run = self._runner().GmshRun(job, NullReporter())
        run.gmsh = self.gmsh
        return run

    def _stage_import_tessellated(self, run, sources, tessellated, healing):
        """``GmshRun.import_geometry``'s tessellated branch, step for step:
        the CAD-mix refusal, the healing note, then ``import_tessellated``
        (feature-angle classification, shells, volumes, entity identity)."""
        if len(tessellated) != len(sources):
            raise ValueError(
                'CAD and tessellated geometry cannot be mixed in one job; '
                'convert the CAD or supply all inputs as surfaces.')
        run.tessellated = True
        if healing.get('healShapes'):
            run.warnings.append(
                'the explicit healing pass was requested but this import '
                'is tessellated, and OCC healing needs CAD. The patch '
                'classification angle is what repairs a surface import.')
            run.ledger.record(
                'gmsh/healing/healShapes', True, False, applied=False,
                note='tessellated import: there is no OCC shape to heal')
        run.import_tessellated(sources, healing)

    def _keep_cad(self, run) -> None:
        """DP-8549. The layers take the CAD volumes away, and Gmsh can then
        write no CAD any more: it is kept for the surface deviation."""
        import tempfile

        from . import reference

        self._layer_cad = None
        intent = getattr(run, 'intent', None) or {}
        if not (intent.get('layers') or {}).get('enabled'):
            return
        try:
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'model.brep'
                if reference.write(self.raw, str(path)):
                    self._layer_cad = path.read_bytes()
        except Exception as error:                           # noqa: BLE001
            print(f'the CAD before the layers was not kept: {error}',
                  file=sys.stderr)

    def _mark_layered(self) -> None:
        """What the model is now that its layers stand on the CAD kept."""
        from . import reference

        if self._layer_cad is None:
            return
        try:
            self._layer_shape = reference.shape(self.raw)
        except Exception as error:                           # noqa: BLE001
            self._layer_cad = None
            print(f'the CAD before the layers was not kept: {error}',
                  file=sys.stderr)

    def _cad_now(self, path) -> bool:
        """Write the CAD of the model to *path*: as it is, or as it was before
        its layers, while its faces are the same. ``False`` where Gmsh cannot
        give all of it."""
        from . import reference

        if reference.write(self.raw, path):
            return True
        if (self._layer_cad is None
                or reference.shape(self.raw) != self._layer_shape):
            return False
        Path(path).write_bytes(self._layer_cad)
        return True

    def _forget_stages(self) -> None:
        self._layer_cad, self._layer_shape = None, ()
        self._stage_run, self._stage_adopted = None, False
        self._stage_background = []
        self._stage_applied = []
        # DP-8083. The fields went with the model before this one: their
        # numbers are given again, and removing one would remove a new field.
        # (What an automatic field held is given back when it is set or off.)
        self._size_tags, self._native_tags, self._growth_tags = [], [], []
        self._user_background, self._combiner_tag = [], None
        self._held_sizes, self._held_key = [], None
        self._user_aniso, self._growth = False, {}
        # DP-8177. And how they combine: Min is not sent to a new model, and
        # the Max of the model before took the largest size everywhere.
        self._user_combiner = 'min'

    def _model_gone(self) -> None:
        """DP-8132. The model was cleared, or another one is current: what
        was played on it is not on the one that comes. A pass on a script
        opened after a run with layers asked Gmsh for the surfaces of those
        layers."""
        self._forget_stages()
        self._build_run, self._unmeshed_facets = None, False
        self._elements_split = False
        self._point_tags, self._point_asked = [], {}
        if getattr(self, '_auto', None):
            self._auto = {'field': None, 'held': self._auto['held']}

    def _stages_import(self, job, paths=None):
        """Import the sources of *job* the way the batch run does: the
        explicit healing pass, the duplicate-face fusion, the farfield and the
        scopes, in ``GeometryStage``'s own functions; a surface mesh (STL,
        OBJ, PLY) through the batch runner's ``import_tessellated``."""
        sources = [str(item) for item in (paths or job.get('geometry') or ())]
        if not sources:
            raise ValueError('a stage import needs at least one source')
        tessellated = [item for item in sources
                       if Path(item).suffix.lower() in TESSELLATED]
        self._forget_stages()
        if tessellated:
            run = self._stage_new_tessellated(job)
            healing = run.intent.get('healing') or {}
            self._stage_import_tessellated(run, sources, tessellated, healing)
        else:
            run = self._stage_new(job)
            healing = run.intent.get('healing') or {}
            run.import_cad_sources(sources, healing)
        run.settle_import(healing)
        # DP-8133: on this model only once the host sets them (stage_structure)
        run.intent = dict(run.intent, structure=[])
        self._stage_run = run
        self._unmeshed_facets = bool(tessellated)
        return self._stage_report(run)

    def stage_adopt(self, job, **_):
        """DP-8164. Give the model on screen, made only with Build solid, the
        *job* a run of it has, so that the stages can be played on it.

        Nothing is imported there, so it had no stage run and its boundary
        layers were left out. The names the build gave go on; the model is
        left as it is."""
        followed = self._build_follower()
        if not any(self._shapes()):
            raise ValueError('nothing has been built yet')
        run = self._stage_new(job)
        run._build_state()
        for name in ('build_surface_names', 'build_volume_names',
                     'build_replaced_names', 'build_dropped_scopes',
                     'build_imported_names', 'generated_names',
                     'build_kinds'):
            if hasattr(followed, name):
                setattr(run, name, getattr(followed, name))
        record = getattr(followed, 'statistics', {}).get('geometryBuild')
        if record:
            run.statistics['geometryBuild'] = record
        run.geometry_built = True
        run.take_build_groups()
        run.take_window_names()
        run.intent = dict(run.intent, structure=[])
        self._stage_run, self._stage_adopted = run, True
        self._stage_background, self._stage_applied = [], []
        return self._stage_report(run)

    def stage_apply(self, names, **_):
        """Play the named stages, in the order given, on the model."""
        run = self._stage_run
        if run is None:
            raise ValueError(
                'there is no stage run: import the geometry with '
                'session.stage_import first')
        unknown = [name for name in names if name not in STAGE_CALLS]
        if unknown:
            raise ValueError('unknown stage ' + ', '.join(map(str, unknown)))
        if set(names) & VOLUME_STAGES:
            run.require_volumes()                            # DP-8906
        for name in names:
            if name == 'layers':
                self._keep_cad(run)
            try:
                for method in STAGE_CALLS[name]:
                    getattr(run, method)()
            except Exception as error:                       # DP-8297
                from .common import MeshFailure
                from .thin_faces import failure_words

                said = failure_words(run, error, str(error))
                run.layering = False
                if said == str(error):
                    raise
                kind = (type(error) if isinstance(error, MeshFailure)
                        else MeshFailure)
                raise kind(said) from error
            self._stage_applied.append(name)
            if name == 'volume_controls':
                self._stage_take_background(run)
            if name == 'curve_controls' and getattr(self, '_auto', None):
                self._compose_background()                      # DP-9481
            if name == 'layers':
                self._mark_layered()
        return self._stage_report(run)

    def stage_entity_controls(self, rows, **_):
        """The entity controls now on the model, for the stages that read them.

        DP-7813, DP-7815. The host sets a row on the model when the person
        adds it, after the import that gave this run its job.
        """
        run = self._stage_run
        if run is not None:
            run.intent = dict(run.intent, entityControls=list(rows or ()))
        return {'rows': len(rows or ())}

    def stage_structure(self, rows, more=False, **_):
        """The structured rows now on the model (DP-8133), which the host set
        there: the layers carry them over. *more*: beside the ones before."""
        run = self._stage_run
        if run is not None:
            before = run.intent.get('structure') or () if more else ()
            run.intent = dict(run.intent, structure=[*before, *(rows or ())])
        return {'rows': len(rows or ())}

    def structure_now(self, rows, **_):
        """*rows* with the numbers their entities have on the model now."""
        run = self._stage_run
        return run.structure_now(rows) if run is not None else list(rows)

    def entities_now(self, dim, tags, **_):
        """The numbers the entities *tags* have on the model now (DP-8133)."""
        run, tags = self._stage_run, [int(tag) for tag in tags]
        return run.entities_now(int(dim), tags)[0] if run is not None else tags

    def _carry_new_fields(self, tags, built=None) -> dict:
        """The entity lists of fields just made: once the layers are on the
        model they name the entities from before them, and at any time one
        that is not in the model ends the process (DP-8109). Returns the
        stage report, for the warnings."""
        run = self._stage_run or self._stage_new({'intent': {}})
        if built is not None:
            run.name_native_fields(built)
        run.carry_fields(tags)
        return {'stages': self._stage_report(run)}

    def stage_window_names(self, rows=None, **_):
        """DP-7986. The names of the job for the built surfaces, once the
        build is played again after an import; the reply is what a build
        step's ``followed`` is. *rows*: those names, on a model nothing was
        imported into, which has no job (DP-8057)."""
        run = self._stage_run or self._build_run
        record = (getattr(run, 'statistics', None) or {}).get('geometryBuild')
        if not record:
            return {}
        if rows and run is self._build_run:
            run.job['builtSurfaces'] = rows
            run.window_names_left = [dict(row) for row in rows]
        run.take_window_names()
        record['surfaces'] = run.built_surfaces()
        return dict(record)

    def stage_unapply(self, names, **_):
        """Take the named stages back off the model (DP-5710).

        The window's geometry build must run on the model the batch run
        builds on: the import, before the boundary layers and the other late
        stages (``runner_v1.GmshRun.execute`` replays ``geometry_build`` at
        the ``geometry`` hook). A stage cannot be undone in Gmsh, so the
        names are taken out of the logged ``session.stage_apply`` entries
        (with any mesh made after the first of them) and the model is rebuilt
        from the rest of the op log, the way ``script_trim`` does. A rebuild
        that fails is undone by rebuilding from the whole log, and the error
        is raised. This operation is a read for the op log (it is not in
        ``_MUTATING_SESSION``): what it changes is the log itself.
        """
        drop = set(names or ())
        unknown = sorted(str(n) for n in drop if n not in STAGE_CALLS)
        if unknown:
            raise ValueError('unknown stage ' + ', '.join(unknown))
        entries = self._log_entries()
        if not any(e.get('op') in ('session.stage_import',
                                   'session.stage_adopt') for e in entries):
            raise ValueError(
                'the op log holds no stage import, so the stages cannot be '
                'taken back off the model')
        kept, removed, rewound = [], [], False
        for entry in entries:
            op = entry.get('op')
            if op == 'session.stage_apply':
                listed = _stage_names(entry)
                left = [n for n in listed if n not in drop]
                if left != listed:
                    rewound = True
                    removed.extend(n for n in listed if n in drop)
                    if not left:
                        continue
                    entry = _with_stage_names(entry, left)
            elif rewound and op in _MESH_OPS:
                continue
            kept.append(entry)
        if not removed:
            return dict(self.stage_report(), removed=[], ops=len(entries))
        try:
            self._rebuild(kept)
        except BaseException:
            self._rebuild(entries)
            raise
        self._write_log(kept)
        return dict(self.stage_report(), removed=removed, ops=len(kept))

    def stage_report(self, **_):
        """What the stages have done so far (a read)."""
        run = self._stage_run
        if run is None:
            return {'active': False, 'ledger': [], 'warnings': [],
                    'statistics': {}, 'unresolvedScopes': [], 'applied': []}
        return self._stage_report(run)

    def _stage_take_background(self, run):
        """The per-volume sizes the volume controls made join the background
        the session composes, as they join the batch run's."""
        known = set(self._stage_background)
        added = [tag for tag in run.background_fields if tag not in known]
        if added:
            self._stage_background = [*self._stage_background, *added]
            self._compose_background()

    def _stage_report(self, run):
        return {'active': True, 'ledger': run.ledger.to_list(),
                'warnings': list(run.warnings),
                'statistics': run.statistics,
                'unresolvedScopes': sorted(set(run.unresolved_scopes)),
                'applied': list(self._stage_applied)}
