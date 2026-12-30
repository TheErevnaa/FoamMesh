"""The project's resident Gmsh session, driven by the Generate actions.

Plan 41 GN12.  One :class:`GenerateController` belongs to an open project.  It
starts (or claims) the resident session on first use, imports the prepared
geometry into it once, applies the stored Gmsh option overrides, and plays
:mod:`generate_actions` on it, recording the stage timeline.  Nothing is
re-imported between actions: 1D, then 2D, inspect, then 3D is three calls on
the same model.

The controller is plain Python (no Qt) so a worker thread can run it and the
page only shows what it reports.
"""
from __future__ import annotations

import contextlib
import logging
from pathlib import Path
import threading
import time
from typing import Callable

from foammesh.core.quantities import names_text

from . import export_writers
from . import generate_actions as actions
from . import option_catalogue as catalogue
from . import session_surface as surface
from .plan_derivation import CELL_SHAPE
from .session import GmshSession, GmshSessionError, claim_idle_session


def _has_operations(case_path) -> bool:
    from .session import session_log_path

    try:
        return session_log_path(case_path).stat().st_size > 0
    except (OSError, TypeError, ValueError):
        return False


_opening_watchers: list = []


def watch_openings(told):
    """DP-8753. Call *told* with the path of every model file and script a
    person opens or merges, once it was read, on the thread that read it;
    returns what stops it."""
    _opening_watchers.append(told)

    def stop() -> None:
        if told in _opening_watchers:
            _opening_watchers.remove(told)
    return stop


def _tell_opened(path) -> None:
    for told in list(_opening_watchers):
        try:
            told(str(path))
        except Exception:                                # noqa: BLE001
            logging.getLogger(__name__).warning(
                'a listener of the opened files failed', exc_info=True)


class GenerateController:
    """Owns the session of one project and the timeline of its stages."""

    def __init__(self, case_path, *, geometry_paths: Callable[[], tuple],
                 overrides: Callable[[], str] | None = None,
                 fields: Callable[[], list] | None = None,
                 point_sizes: Callable[[], list] | None = None,
                 entities: Callable[[], list] | None = None,
                 automatic: Callable[[], dict] | None = None,
                 profile=None, session_factory: Callable | None = None,
                 on_stage: Callable | None = None,
                 intent: Callable[[], dict] | None = None,
                 job: Callable[[], dict] | None = None):
        self.case_path = Path(case_path)
        self._geometry_paths = geometry_paths
        self._overrides = overrides
        self._fields = fields
        self._fields_key = None
        self._sizes_key = None
        self._point_sizes = point_sizes
        self._point_sizes_key = None
        self._entities = entities
        self._entities_key = None
        self._automatic = automatic
        self._automatic_key = None
        self._growth_key = None
        self._automatic_on = False
        self._reimporting = False
        self._profile = profile
        self._session_factory = session_factory
        self._on_stage = on_stage
        #: Plan 48 GM3. The job intent (as the batch run reads it) of the
        #: page controls; ``None`` keeps the controller to the Options text.
        self._intent = intent
        #: Plan 48 RR (DP-4009). The job the batch run would be given (its
        #: scope maps, names and pairs), which the shared stage functions
        #: read in the session. ``page_intent_reader`` hands one on its
        #: reader; without either the stages are not applied.
        self._job = job if job is not None else getattr(intent, 'job', None)
        #: DP-8028. ``{patch_uuid: name}`` as the Geometry page has them.
        self._names = getattr(intent, 'names', None)
        self._stage_on = False
        self._stage_digest = None
        self._stage_done: set = set()
        self._ledger_stage: list = []
        #: DP-6545: the Netgen guard's lines of the last generate.
        self._ledger_netgen: list = []
        self.stage_statistics: dict = {}
        #: DP-5710: the entity rows and geometry of the model just before the
        #: late stages were applied (the model a build and the batch run's
        #: ``geometry_build`` work on), served to the pickers while the late
        #: stages are on the model.
        self._pick_snapshot: dict | None = None
        #: DP-8364. The same, of the bodies before the outer domain.
        self._bodies_snapshot: dict | None = None
        self._pick_dir: str | None = None
        self._import_key = None
        self._page_key = None
        self._page_names: set = set()
        #: what Gmsh held for an option before the page first wrote it
        self._held_before: dict = {}
        self._overrides_key = None
        self._override_names: set = set()
        #: DP-9490: the page's options were sent after those of the list
        self._overrides_stale = False
        self._importer_names: set = set()
        #: DP-9479: ``name -> value`` as the page last sent it
        self._page_values: dict = {}
        #: DP-9480: the options the automatic field holds were let go of, to
        #: be written, and wait to be held again
        self._hold_lifted = False
        #: DP-7727: the settings the mesh in the session was made with
        self._meshed_with = None
        self._guided = False
        self._new_surface(())
        self._surface_faults: dict = {}
        self._ledger_import: list = []
        self._ledger_page: list = []
        self._ledger_overrides: list = []
        self._session: GmshSession | None = None
        self._imported: tuple = ()
        self._lock = threading.RLock()
        self._builder = None
        self._opened: list = []
        #: SG15A: key of the accepted run's mesh the session was loaded with
        self._loadedRunMeshKey = None
        self.timeline = actions.Timeline()
        self.warnings: list[str] = []
        #: DP-8331. What still holds for the model, by where it is from.
        self._standing: dict = {}
        #: Plan 48 TL: the project's time limits (seconds, 0 = none) for the
        #: calls Gmsh 4.15.2 can leave hanging; a kind not here has its
        #: default (``generate_actions.DEFAULT_LIMITS``).
        self.limits: dict = {}

    # -- time limits (Plan 48 TL) --------------------------------------- #

    def _limit_table(self) -> dict:
        return self.__dict__.setdefault('limits', {})

    def time_limits(self) -> dict:
        """Every kind's limit in seconds, as the next call would use it."""
        table = self._limit_table()
        return {kind: actions.limit_for(kind, table)
                for kind in actions.DEFAULT_LIMITS}

    def set_time_limit(self, kind: str, seconds) -> dict:
        """Set the limit of one kind of call; ``None`` restores its default."""
        if kind not in actions.DEFAULT_LIMITS:
            raise actions.ActionRefusal(
                f'"{kind}" has no time limit; they are: '
                + ', '.join(actions.DEFAULT_LIMITS))
        if seconds is None:
            self._limit_table().pop(kind, None)
            return self.time_limits()
        try:
            value = float(seconds)
        except (TypeError, ValueError):
            raise actions.ActionRefusal(
                'a time limit is a number of seconds, 0 for none') from None
        if value < 0 or value != value:
            raise actions.ActionRefusal(
                'a time limit is a number of seconds, 0 for none')
        self._limit_table()[kind] = value
        return self.time_limits()

    def _limit(self, kind: str, per_call=None) -> float:
        if per_call is not None:
            try:
                value = float(per_call)
            except (TypeError, ValueError):
                raise actions.ActionRefusal(
                    'the time limit is a number of seconds, 0 for none'
                    ) from None
            if value < 0:
                raise actions.ActionRefusal(
                    'the time limit is a number of seconds, 0 for none')
            return value
        return actions.limit_for(kind, self._limit_table())

    # -- the session ---------------------------------------------------- #

    @property
    def session(self) -> GmshSession | None:
        return self._session

    @property
    def opened_files(self) -> tuple:
        """The files opened or merged as the model (GN5)."""
        return tuple(str(path) for path in self._opened)

    def import_waits(self) -> bool:
        """DP-8343. Whether the project holds an import that is not prepared,
        so that nothing can be built on it or picked in it."""
        if self._opened or self._geometry_paths():
            return False
        from foammesh.core.geometry.store import (
            GeometryArtifactStore, STAND_IN)
        return any(not entry.get(STAND_IN) for entry
                   in GeometryArtifactStore(Path(self.case_path)).entries())

    def profile(self):
        if self._profile is None:
            from .launch_profiles import configured_profiles
            self._profile = configured_profiles({})[0]
        return self._profile

    def read_intent_from(self, intent) -> None:
        """DP-7899. Read the page controls and the job from here on with
        *intent* (``page_intent_reader`` of the case that is open)."""
        with self._lock:
            self._intent = intent
            self._job = getattr(intent, 'job', None)

    def ensure_session(self) -> GmshSession:
        with self._lock:
            if self._session is not None and self._session.alive:
                return self._session
            if self._session_factory is not None:
                session = self._session_factory(self.case_path)
            else:
                session = claim_idle_session(self.profile(), self.case_path)
                if session is None:
                    session = GmshSession(self.profile(), self.case_path)
                    session.start()
            lost, opened = self._lost(), list(self._opened)
            self._session = session
            try:
                session.time_limits = self._limit_table()
            except AttributeError:
                pass
            self._imported = ()
            self._opened = []
            self._model_blank = None
            if lost and opened:
                # DP-8042. The file is still what was to be meshed.
                self._opened, session.lost = opened, lost
            return session

    #: The prepared geometry a script was opened over, or ``None``.
    _opened_over = None

    # -- DP-8042: a model that a restart did not bring back ---------------- #

    def _lost(self) -> str:
        """Why the last restart did not bring the model back, or ``''``."""
        lost = getattr(self._session, 'lost', '')
        return lost if isinstance(lost, str) else ''

    def _given_up(self) -> bool:
        return self._lost() == GmshSession.GIVEN_UP

    def _lost_words(self) -> str:
        if self._given_up():                                 # DP-8452
            said = 'Putting the model back was cancelled. '
            if self._opened:
                return said + ('Open %s again to mesh it, or close and open '
                               'the case to mesh its own geometry' % Path(
                                   str(self._opened[0])).name)
            return said + ('The next run makes it from the geometry of the '
                           'case again')
        reason = self._lost().removeprefix('session.replay: ')
        head, _, rest = reason.partition(': ')
        if rest and head.isidentifier():
            reason = rest
        if self._opened:
            return ('the model of %s could not be put back after the last run '
                    'stopped (%s). Open the file again to mesh it, or close '
                    'and open the case to mesh its own geometry' % (
                        Path(str(self._opened[0])).name, reason))
        return ('the model could not be put back after the last run stopped '
                '(%s). The next run makes it from the geometry of the case '
                'again' % reason)

    def _begin_again(self) -> None:
        """Start a lost model anew. One made from the case is made again by
        the caller; of an opened file only the person can say which it is."""
        if not self._lost():
            return
        if self._opened:
            raise actions.ActionRefusal(self._lost_words())
        self._session.call('session.clear_model')
        self._model_restarted()
        self._model_blank = None        # what was built here is built again
        self._session.lost = ''

    #: DP-7986. Whether the model is empty. Only then is the geometry imported
    #: without a ``clear`` before it. ``None``: as empty as its op log is.
    _model_blank = None

    # -- DP-8351: settings that cannot be read ----------------------------- #

    #: Why the pages cannot be read, or ``''``.
    _unread = ''
    #: The model in the session is to be meshed, not only looked at.
    _for_a_mesh = False
    #: It was imported for a look, without what the pages could not say.
    _looked = False

    def _refuse_unread(self) -> None:
        """Refuse what makes cells, or goes on from the model that is meshed,
        while the pages cannot be read. The run refuses them in these words.

        MEASURED: with a target size the page refuses, 3D went on without any
        setting and without the unit, and said "done" of a part 1000 times
        too large."""
        self.page_intent()
        if self._unread:
            raise actions.ActionRefusal(self._unread)

    def _look_job(self) -> dict | None:
        """The job of the parts of the pages that make the model, for a look
        at it while another part is refused."""
        look = getattr(self._intent, 'look', None)
        try:
            return look() if look is not None else None
        except Exception:                                # noqa: BLE001
            return None                          # the reason has been said

    def _can_be_read(self) -> bool:
        self.page_intent()
        if self._unread:
            return False
        try:
            return self._job is None or bool(self._job())
        except Exception:                                # noqa: BLE001
            return False

    #: DP-8510. Gmsh is reading the prepared geometry: minutes for millions
    #: of triangles.
    reading_geometry = False

    #: DP-8552. What lasts longer is a run with a Cancel. A little more than
    #: the half second after which a page makes a run of its own step.
    LONG_SECONDS = 0.8
    READING = ('Gmsh reads the imported geometry. This can take minutes with '
               'millions of triangles; Cancel in the status bar stops it.')

    @contextlib.contextmanager
    def as_a_run(self, name: str):
        """DP-8552. What is done here is a run like the others when it takes
        long, whoever asked for it: said in the status bar, with its Cancel.

        After a Cancel the model is put back and the caller gets a refusal
        that says so. Nothing is begun while another run of the case goes on:
        that one has the Cancel, and what follows it is its page's to do."""
        from foammesh.core.facade.plan48.pa2_routes import (
            begin_putting_back, begin_session_action)
        from foammesh.core.jobs import session_actions

        if threading.current_thread() is threading.main_thread():
            yield               # the window waits: nobody could press Cancel
            return
        turn, handle, ended, failed = threading.Lock(), None, False, None

        def begin():
            nonlocal handle
            with turn:
                if ended or session_actions.active(
                        getattr(self, 'case_path', None)):
                    return
                handle = begin_session_action(self, name)
                if handle is not None and self.reading_geometry:
                    handle.output(self.READING)

        timer = threading.Timer(self.LONG_SECONDS, begin)
        timer.daemon = True
        timer.start()
        try:
            yield
        except Exception as error:                       # noqa: BLE001
            failed = error
        finally:
            with turn:
                ended = True
            timer.cancel()
        if handle is None or handle.finish(
                failed is None, str(failed or '')) != 'cancelled':
            if failed is not None:
                raise failed
            return
        if failed is None and getattr(self._session, 'alive', True):
            return                      # it was done before the Cancel came
        problem, back = '', begin_putting_back(self)
        try:
            self.recover()
        except Exception as error:                       # noqa: BLE001
            problem = str(error) or type(error).__name__
        if back is not None:
            back.finish(not problem, problem)
        if failed is not None:
            raise actions.ActionRefusal('Cancelled. ' + (
                problem[:1].upper() + problem[1:].rstrip('.') + '.'
                if problem else 'The model is as it was.')) from failed

    def ensure_geometry(self, *, late: bool = True,
                        domain: bool | None = None) -> dict:
        """The model, with the prepared geometry in it (``_the_model``)."""
        with self._lock:
            outer = self._for_a_mesh
            if late and (self._opened or self._geometry_paths()
                         or self._built()):
                self._refuse_unread()
            self._for_a_mesh = outer or late
            try:
                return self._the_model(late=late, domain=domain)
            finally:
                self._for_a_mesh = outer

    def _the_model(self, *, late: bool, domain: bool | None) -> dict:
        """Import the prepared geometry once; later calls change nothing.

        Plan 48 GM3. The importer options are applied before the import and
        the page controls after it, in the order the batch run uses; a change
        to an importer option after the import re-imports.

        *domain* (``None``: as *late*): DP-8364, with the outer domain cut
        round a built model. A model a person builds on and picks from is the
        built one, so there the cut is played after it, for a mesh.
        """
        domain = late if domain is None else domain
        with self._lock:
            session = self.ensure_session()
            if domain and self._uncut and not self._has_build():
                self._uncut = False
            self._begin_again()
            if self._opened and self._opened_over is not None \
                    and self._opened_over != tuple(
                        str(Path(p)) for p in self._geometry_paths()):
                # the geometry was prepared anew since the script was opened
                self._imported, self._opened = tuple(self._opened), []
                self._opened_over = None
            if self._opened:
                # a file the user opened (GN5) is the model: it is never
                # replaced by the prepared geometry
                self.apply_page_controls()
                self.apply_overrides_if_changed()
                self.apply_fields()
                return {'imported': False, 'paths': (), 'opened': True}
            paths = tuple(str(Path(p)) for p in self._geometry_paths())
            if not paths and self._built():
                # a model built here, from primitives, is the geometry
                self._bring_build_back()
                if domain:
                    self._stages_of_build()
                    if self._domain_due():
                        if self._controls_on() and self._only_built():
                            self._build_again()
                            self._stages_of_build()
                        self._cut_domain()
                self.apply_page_controls()
                self.apply_overrides_if_changed()
                self.apply_fields()
                if late:
                    self.apply_late_stages()
                return {'imported': False, 'paths': (), 'built': True}
            if not paths and not late and not self._imported \
                    and session.call('model.getEntities'):
                # DP-8589. What a script made is looked at as it is.
                return {'imported': False, 'paths': ()}
            if not paths:
                raise actions.ActionRefusal(
                    'there is no prepared geometry to mesh; prepare the '
                    'geometry first')
            if paths == self._imported:
                if (not self._reimporting and self._looked
                        and self._can_be_read()
                        and self._reimport('the settings can be read again',
                                           late=late, domain=domain)):
                    return {'imported': True, 'paths': paths,
                            'reimported': True}
                if (not self._reimporting and self._importer_changed(paths)
                        and self._reimport('an importer option changed',
                                           late=late, domain=domain)):
                    return {'imported': True, 'paths': paths,
                            'reimported': True}
                if (not self._reimporting and self._stage_on
                        and self._stage_changed(paths)
                        and self._reimport('a stage input changed',
                                           late=late, domain=domain)):
                    return {'imported': True, 'paths': paths,
                            'reimported': True}
                if domain and self._domain_due():
                    if (not self._reimporting and self._controls_on()
                            and self._reimport(
                                'the outer domain goes round the model',
                                late=late, domain=True)):
                        return {'imported': True, 'paths': paths,
                                'reimported': True}
                    self._cut_domain()
                self.apply_page_controls()
                self.apply_overrides_if_changed()
                self.apply_fields()
                if late:
                    self.apply_late_stages()
                return {'imported': False, 'paths': paths}
            blank = self._model_blank
            if blank is None:
                blank = not _has_operations(self.case_path)
            if self._imported or not blank:
                # DP-7986. Also when nothing is known to be imported: an
                # import that stopped half-way leaves its part, and a new
                # process goes on with the op log of the one before. A model
                # made again from a log with two imports and no clear between
                # them held every built solid twice.
                session.call('clear')
                session.call('model.add', 'foammesh')
            self._model_blank = False
            self.apply_importer_options(paths)
            self._forget_stages()
            self.reading_geometry = True
            try:
                with self.as_a_run('Read the geometry'):
                    self._import_paths(paths)
                    self._replay_build(paths)
            finally:
                self.reading_geometry = False
            self._own_groups().make_again(session)
            self._imported, self._emptied = paths, False
            self._loadedRunMeshKey = None
            self._fields_key = None
            self._sizes_key = None
            self._automatic_key = None
            self._growth_key = None
            self._point_sizes_key = None
            self._entities_key = None
            self._page_key = None
            self._overrides_key = None
            if domain and self._domain_due():
                self._cut_domain()
            self.apply_page_controls()
            self.apply_overrides_if_changed()
            self.apply_fields()
            self._structure_again(paths)
            if late:
                self.apply_late_stages()
            return {'imported': True, 'paths': paths}

    # -- DP-8364: the outer domain round a built model --------------------- #

    #: The stage of the outer domain. Not one of ``LATE_STAGES``: it comes
    #: before every control, as in the run.
    DOMAIN_STAGE = 'outer_domain'
    #: The model is imported without its outer domain, to build on it.
    _uncut = False
    #: Whether the job the model was made from cuts the domain after a build.
    _domain_after = False

    def _has_build(self) -> bool:
        from .execution import has_built_model

        return has_built_model(self.case_path)

    def _domain_due(self) -> bool:
        return bool(self._stage_on and self._domain_after
                    and self.DOMAIN_STAGE not in self._stage_done)

    def _controls_on(self) -> bool:
        """Whether anything that follows the outer domain in a run is on the
        model already."""
        return bool(self._stage_done) or any(
            key is not None for key in (
                self._page_key, self._fields_key, self._sizes_key,
                self._entities_key, self._point_sizes_key,
                self._growth_key, self._automatic_key))

    def _cut_domain(self) -> None:
        self._bodies_snapshot = self._pick_state()
        self._apply_stages((self.DOMAIN_STAGE,))

    #: The pickers show the model the pages' controls are set on.
    _pick_cut = False

    def bodies_to_pick(self, wanted: bool = True) -> bool:
        """A build step picks the bodies; the controls of the pages are set
        on what the outer domain left of them. True when the model to pick
        from is another one now."""
        with self._lock:
            if self._opened or not self._domain_wanted():
                return False
            if self._has_build() or self._built():
                changed, self._pick_cut = self._pick_cut == wanted, not wanted
                return changed
            if self._uncut == wanted or (wanted and self._passes()):
                return False
            self._uncut = wanted
            return True

    def _shape_session(self):
        """The session a build step is run in: the bodies as they are, with
        no outer domain cut round them yet, as in the run."""
        with self._lock:
            self._uncut = True
            if self.DOMAIN_STAGE in self._stage_done:
                if self._geometry_paths():
                    self._reimport('the model is built on')
                elif self._only_built():
                    self._build_again()
                else:
                    self._rewind_late_stages((self.DOMAIN_STAGE,))
            return self._build_session(domain=False)

    #: DP-7735. The structured rows "Apply to model" set on this model, and
    #: the geometry they were set on.
    _structured = None
    _structured_on = ()
    #: "Make structured" marks the model itself, before there is a row of it.
    structured_directly = False

    def apply_structure(self, ops) -> dict:
        """Set the structured rows of the Structure page on the model.

        DP-7735. Gmsh has no call that takes one back, so a list that differs
        from the one on the model makes the model start again from the
        prepared geometry first, as :meth:`apply_entity_controls` does.
        """
        from . import structure
        with self._lock:
            self._build_session()
            ops = list(ops or ())
            if self.structure_differs(ops):
                before, self._structured = self._structured, None
                if not self._reimport('the structured rows changed'):
                    self._structured = before
            elif self._layers_replaced(ops):
                # DP-8133. The rows name the entities from before the layers:
                # these ones are on the model already, and others go on
                # before it is grown.
                if self._structured:
                    return self._structured_reply
                if not self._reimport('structured rows were applied'):
                    raise ValueError(self.warnings[-1])
            result = structure.apply_to_session(self._session.call, ops)
            self._tell_structure(ops)
            self._structured_reply = result
            if ops:
                self._structured, self._structured_on = ops, self._imported
            return result

    _structured_reply: dict = {}

    def _tell_structure(self, ops) -> None:
        """The rows on the model, for the layer stage to carry (DP-8133)."""
        if self._stage_on:
            self._session.call('session.stage_structure', list(ops))

    def _layers_replaced(self, ops) -> bool:
        """Do the layers on the model stand in place of an entity of *ops*?"""
        if not (ops and self._stage_on and 'layers' in self._stage_done):
            return False
        ops = [op for op in ops if op.get('enabled', True)]
        now = self._session.call('session.structure_now', ops)
        return isinstance(now, list) and [
            list(op['tags']) for op in now] != [
            list(op['tags']) for op in ops]

    def structure_differs(self, ops) -> bool:
        """True when the model carries structured rows other than *ops*."""
        return bool((self.structured_directly or self._structured)
                    and repr(list(ops or ())) != repr(self._structured))

    def follow_structure(self, ops) -> None:
        """Put the model on the rows the page holds now.

        DP-7937. A row taken off the table stayed on the model until "Apply
        to model" was pressed, so Hex-dominant meshed by the removed row. A
        model that carries no rows is left as it is.
        """
        with self._lock:
            if self.structure_differs(ops):
                self.apply_structure(ops)

    def hex_dominant(self, ops, level=1, conformity=0) -> dict:
        """The Hex-dominant action, by the rows *ops* and the sizes as they
        are now.

        DP-7937. MEASURED: rows applied to a meshed model changed nothing
        either, as Gmsh starts from the edges it has.

        DP-8928. So every press starts from the edges. MEASURED (4.15.2, a
        box): only surfaces made in the same pass are recombined into
        hexahedra. On those of the press before, or of 2D or 3D, there were
        167, 0, 167, ... of them, and alone Gmsh could end.
        """
        from . import structure
        with self._lock:
            if self._opened or self._geometry_paths() or self._built():
                self._refuse_unread()
            call = self._build_session().call
            self.follow_structure(ops)
            settings = self._mesh_settings()
            self._unmeshed, self._only_pass = False, 0
            self._meshed_with = None
            call('mesh.generate', 1)
            done = structure.hex_dominant_on_session(call, level, conformity)
            self._meshed_with = settings
            inverted = actions.inverted_notes(
                {'quality': call('session.measure')})
            if inverted:                                 # DP-8350
                done = dict(done, note=' '.join(
                    filter(None, (done.get('note'), inverted[0] + '.'))))
            return done

    def _structure_again(self, paths) -> None:
        """The applied structured rows, on the model imported again."""
        from . import structure
        ops, self._structured = self._structured, None
        self.structured_directly = False
        if not ops:
            return
        if tuple(paths) != tuple(self._structured_on):
            self.warnings.append(
                'the geometry changed after the structured rows were applied '
                'to the model; apply them again on the Structure page')
            return
        try:
            structure.apply_to_session(self._session.call, ops)
        except ValueError as error:
            self.warnings.append(str(error))
            return
        self._tell_structure(ops)
        self._structured = ops

    # -- Plan 48 RR (DP-4009): the shared stages --------------------------- #

    #: The stages that follow the fields, in the batch run's order. The
    #: physical groups are named before any mesh pass, as the batch run does:
    #: MEASURED on the sphere farfield case, the volume pass of a model that
    #: has its groups meshes 164,418 tetrahedra against 164,346 for the same
    #: model named afterwards.
    LATE_STAGES = ('boundary_surfaces', 'layers', 'periodic', 'groups',
                   'recombination', 'automatic_structuring')
    TESSELLATED = ('.stl', '.obj', '.ply')

    def _stage_job(self, paths):
        """The job the stage functions read, or ``None`` when this model does
        not take them (no job wired, or a model opened or built here). A
        surface-mesh source (STL, OBJ, PLY) takes them like a CAD one: the
        session gives it the entity identity the batch run gives it
        (DP-5000)."""
        if self._job is None or self._opened:
            return None
        from . import execution
        try:
            try:
                job = self._job()
            except Exception:                            # noqa: BLE001
                job = None if self._for_a_mesh else self._look_job()
                if job is None:
                    raise
                self._looked = True
            if self._uncut and ((job.get('intent') or {}).get(
                    'farfield') or {}).get('enabled'):
                job = dict(job, domain_after_build=True)     # DP-8364
            return self._in_round_patches(job) if self._round else job
        except execution.ExecutionError as error:
            raise actions.ActionRefusal(str(error)) from error
        except Exception as error:                       # noqa: BLE001
            if self._for_a_mesh and not self._no_size_known(error):
                raise actions.ActionRefusal(str(error)) from error
            self._looked = True
            text = f'the job the stages read could not be built: {error}'
            if text not in self.warnings:
                self.warnings.append(text)
            return None

    def _replay_build(self, paths=()) -> None:
        """DP-5724. Build the project's geometry build on a fresh import.

        A changed stage input (the roles a 2D-case build declares go into the
        job's ``surfaceCategories``), a changed importer option or a reopened
        case imports the prepared geometry again; without this the session
        held the pipe again while the build panel listed the built slab, the
        group table showed the pipe's groups and the declared roles were
        dropped as groups that had gone. The steps are the op log's, the
        ones the batch run replays at its ``geometry`` hook.

        DP-5738. They are logged again, marked ``again`` with the step's
        place in the build: a model rebuilt from the log (the late-stage
        rewind, crash recovery, a checkpoint) has the build after the import,
        and the build list skips the marked copies, so no step is made
        twice."""
        from .execution import geometry_build_steps, only_the_seed

        steps = geometry_build_steps(self.case_path)
        send = getattr(self._session, '_send', None)
        if not steps or send is None:
            return
        if paths and only_the_seed(self.case_path, paths):
            # DP-8049. A run gives a model made only here a throw-away solid
            # to import; the build starts from nothing, as in the run.
            send('model.occ.remove',
                 [self._session.call('model.getEntities', 3), True], {}, None,
                 again='seed')
            send('model.occ.synchronize', [], {}, None, again='seed')
        for index, step in enumerate(steps, 1):
            response = send('session.build', [step['kind']],
                            dict(step['params']), None, again=index - 1)
            if not response.get('ok'):
                raise actions.ActionRefusal(
                    'the geometry build could not be made again on the '
                    + ('re-imported' if paths else 'new')
                    + ' model: step %d (%s): %s' % (
                        index, step['kind'], response.get('error')))
            if self._builder is not None:
                self._builder.learn(index - 1, response.get('result'))
        self._name_built_groups()
        self._renew_built_surfaces(paths)

    def _renew_built_surfaces(self, paths=()) -> None:
        """DP-7986. The saved names of the built surfaces, from the model as
        it is now: what an older or a changed model left there would name
        surfaces of this one. Never while a mesh is published (DP-7902)."""
        from . import geometry_build

        rows = geometry_build.built_surface_rows(self.case_path)
        if not rows:
            return
        response = self._session._send(
            'session.stage_window_names', [],
            {} if paths else {'rows': rows}, None)
        followed = response.get('result') if response.get('ok') else None
        if not followed:
            return
        try:
            geometry_build.refuse_while_meshed(self.case_path, 'patch names')
        except Exception as error:                       # noqa: BLE001
            if getattr(error, 'code', '') != 'task_locked':
                raise
            return
        geometry_build.save_read_surfaces(
            self.case_path, followed.get('replaced'),
            followed.get('surfaces'), followed.get('volumes'))
        if self._builder is not None:
            self._builder._replaced = None               # read again

    def _name_built_groups(self) -> None:
        """DP-5728. Give the replayed build's groups the names the person
        gave them in the physical-group table.

        The replay makes the groups a preset declares under the preset's
        names (``front``, ``back``). A rename in the group table is followed
        into the role rows, and that changes ``surfaceCategories``, a stage
        input, so the next read imports again and replays: the session held
        ``front`` again and the next follow put the row back to it (live
        walk wg_roles, run 6). The role rows are the record of the rename;
        each group holding exactly a row's surfaces takes the row's name,
        under its own tag, logged marked ``again`` (DP-5738): a rebuild from
        the log names them as here, and the build list skips them."""
        from . import geometry_build

        rows = [r for r in geometry_build.load_roles(self.case_path)
                if r.get('surfaces') and int(r.get('dim', 2)) == 2]
        send = getattr(self._session, '_send', None)
        if not rows or send is None:
            return
        response = send('session.physical_groups', [], {}, None)
        if not response.get('ok'):
            return
        groups = (response.get('result') or {}).get('groups') or ()
        taken = {(int(g['dim']), str(g['name'])) for g in groups}
        for row in rows:
            held = {int(t) for t in row['surfaces']}
            name = str(row['name'])
            group = next((g for g in groups if int(g['dim']) == 2
                          and {int(t) for t in g['entities']} == held), None)
            if group is None or group['name'] == name or (2, name) in taken:
                continue
            tag = int(group['tag'])
            send('model.removePhysicalGroups', [[[2, tag]]], {}, None,
                 again='names')
            send('model.addPhysicalGroup', [2, sorted(held)],
                 {'tag': tag, 'name': name}, None, again='names')
            taken.discard((2, str(group['name'])))
            taken.add((2, name))

    def _stages_of_build(self) -> None:
        """DP-8164. The stages of a model made only with Build solid.

        A pass on such a model grew no boundary layers although the page had
        them on, and a run grew them. The model is given the job of the run;
        it is made again when what the stages read has changed since."""
        from . import execution

        job = self._stage_job(())
        if job is None:
            return
        digest = repr((execution.stage_inputs(job),
                       job.get('builtCategories')))
        if self._stage_on and digest == self._stage_digest:
            return
        if self._stage_on or (self._page_key is not None
                              and self._page_key[1]):
            # neither a stage nor a recombine mark can be taken back
            if self._only_built():
                self._build_again()
            elif self._stage_on:
                self._reimport('a stage input changed')     # says it waits
                return
        job = self._with_fitted_layers(job, digest)
        try:
            report = self._session.call('session.stage_adopt', job)
        except Exception as error:                       # noqa: BLE001
            self._stage_failed(error)
        self._stage_on, self._stage_digest = True, digest
        self._domain_after = bool(job.get('domain_after_build'))
        self._stage_done, self._sizes_key = set(), None
        self._take_stage_report(report)

    #: What changes the shapes of the model, and no build step makes again.
    _OWN_SHAPES = ('session.script', 'session.geo_lines',
                   'session.onelab_run', 'session.coherence',
                   'session.create_topology', 'model.geo.', 'model.occ.')

    def _only_built(self) -> bool:
        """Whether making the build steps again gives the model on screen:
        no script and no other edit changed its shapes since."""
        from .session import read_op_log

        own = False
        for entry in read_op_log(self.case_path):
            op = str(entry.get('op') or '')
            own = op not in ('clear', 'session.clear_model') and (
                own or op.startswith(self._OWN_SHAPES))
        return not own

    def _build_again(self) -> None:
        """Empty the model and make every step of Build solid again."""
        self._model_blank = None
        self._bring_build_back()

    def _stage_changed(self, paths) -> bool:
        from . import execution

        if self._unread:
            return False                 # what is there stays until it is read
        looked = self._looked
        job = self._stage_job(paths)
        if self._looked != looked:       # nor is it, when its job is refused
            self._looked = looked
            return False
        if job is None:
            return False
        return repr(execution.stage_inputs(job)) != self._stage_digest

    #: DP-7829. Where in the timeline the model in the session starts: what
    #: was meshed before is not in it.
    _passes_from = 0
    #: What the mesh handed to the viewport was made on, and by.
    _handed: dict | None = None

    def _new_model(self) -> None:
        self._passes_from = len(getattr(
            getattr(self, 'timeline', None), 'stages', ()))

    def _passes(self) -> list:
        return [{'title': stage.title, 'seconds': stage.seconds,
                 'ok': stage.ok}
                for stage in self.timeline.stages[self._passes_from:]]

    def meshed_entities(self) -> list | None:
        """DP-7829. The ``(dim, tag)`` pairs of the model the mesh in the
        viewport was made on; ``None`` when none was handed over here."""
        return list(self._handed['entities']) if self._handed else None

    #: DP-8025. ``(stage digest, intent)``: what of the intent the model has
    #: otherwise (thinner layers, another surface algorithm under them), for
    #: what was asked for in that digest.
    _fitted_layers: tuple | None = None
    _stage_on = False

    def _refit_layers(self, action_id: str, error, first: bool) -> tuple | None:
        """DP-8025. Grow thinner layers after a pass that failed on them.

        The batch run does so for a layer the geometry cannot carry, and the
        session asks the same code (``runner_v1.LayerFitLadder``); before, it
        ended in Gmsh's "PLC Error" on a case the batch run meshed. Returns
        what was done, once the model is there again with them; ``None``
        when thinner layers would not help.
        """
        session = self._session
        if not (self._stage_on and 'layers' in self._stage_done
                and session is not None and session.alive):
            return None
        try:
            answer = session.call('session.layer_refit', first)
        except Exception:                                # noqa: BLE001
            return None                      # the failure itself is reported
        answer = answer if isinstance(answer, dict) else {}
        stages = self.timeline.stages
        failed = (stages[-1] if stages and stages[-1].action == action_id
                  and not stages[-1].ok else None)
        if answer.get('refused'):
            if self._fitted_layers:
                # the next pass imports again, with the layers asked for
                self._fitted_layers = self._stage_digest = None
            if failed is not None:
                failed.error = answer['refused']
            raise RuntimeError(answer['refused']) from error
        if not answer.get('layers'):
            return None
        notes = tuple(answer.get('notes') or ())
        if failed is not None:
            stages.pop()                     # the pass goes on
        fitted = {key: answer[key] for key in ('layers', 'algorithms')
                  if answer.get(key)}
        self._fitted_layers = (self._stage_digest, fitted)
        self._reimport('the boundary layers are grown another way', late=True)
        # DP-8532: of the model, so of every pass on it.
        self._standing = dict(self._standing, layers=notes)
        return notes

    def _with_fitted_layers(self, job, digest):
        """*job* with the layers that fitted it, or as asked for."""
        if self._fitted_layers and self._fitted_layers[0] == digest:
            return dict(job, intent={**(job.get('intent') or {}),
                                     **self._fitted_layers[1]})
        self._fitted_layers = None
        self._standing = dict(self._standing, layers=())
        return job

    def _refuse_layers_as_grown(self, stage, rows: int, first: bool):
        """DP-8532. What a run asks of the layers once the volume is meshed.

        ``None`` when they are good. Otherwise as :meth:`_refit_layers`: the
        model is there again with other layers, and the rows from *rows* on
        are gone with the mesh they made; or the pass is refused and its mesh
        taken away, as a run leaves none.
        """
        if not (self._stage_on and 'layers' in self._stage_done):
            return None
        session = self._session
        try:
            session.call('session.layer_check')
            return None
        except Exception as error:                       # noqa: BLE001
            del self.timeline.stages[rows:]
            stage.ok, stage.error = False, str(error)
            self.timeline.stages.append(stage)
            if not session.alive:
                raise
            try:
                notes = self._refit_layers(stage.action, error, first)
                if notes is None:
                    raise
            except Exception:
                if session.alive:
                    session.call('model.mesh.clear')
                raise
            return notes

    def _forget_stages(self) -> None:
        self._new_model()
        self._stage_on = False
        self._stage_digest = None
        self._stage_done = set()
        self._ledger_stage = []
        self._pick_snapshot = self._bodies_snapshot = None
        self._surface_faults = {}
        self._standing = dict(self._standing, stages=())

    def _import_paths(self, paths) -> None:
        """Bring the geometry into the model: through the shared stage
        functions when the job is known, plainly otherwise."""
        session = self._session
        if surface.files(paths) != self._surface_on:
            self._new_surface(paths)
        self._looked = bool(self._unread)
        job = self._stage_job(paths)
        if job is None:
            # The importer options were set before this import by
            # ensure_geometry (apply_importer_options, then apply_overrides
            # for the rest once the geometry is in).
            for path in paths:
                session.import_geometry(path)
            return
        from . import execution
        runtime = [str(session.runtime_path(path)) for path in paths]
        digest = repr(execution.stage_inputs(job))
        job = self._with_fitted_layers(job, digest)
        try:
            try:
                report = session.call('session.stage_import', job, runtime)
            except Exception:                            # noqa: BLE001
                if not self._round:
                    raise
                # The surface cannot be cut into round patches.
                self._round, self._not_round = False, 'cut'
                session.call('clear')
                session.call('model.add', 'foammesh')
                job = self._stage_job(paths)
                digest = repr(execution.stage_inputs(job))
                self._fitted_layers = None
                report = session.call('session.stage_import', job, runtime)
        except Exception as error:                       # noqa: BLE001
            self._stage_failed(error)
        self._stage_on = self._unmeshed = True
        self._domain_after = bool(job.get('domain_after_build'))
        self._stage_digest = digest
        self._stage_done = set()
        self._take_stage_report(report)

    def _take_stage_report(self, report) -> None:
        report = report or {}
        self._ledger_stage = list(report.get('ledger') or ())
        self.stage_statistics = dict(report.get('statistics') or {})
        said = tuple(report.get('warnings') or ())
        self._standing = dict(self._standing, stages=(
            *self._standing.get('stages', ()), *said))
        for text in said:
            if text not in self.warnings:
                self.warnings.append(text)

    def _stage_failed(self, error) -> None:
        """A stage the batch run would also refuse. The model holds a
        half-made import, so it is emptied and the next action starts again."""
        try:
            self._session.call('clear')
            self._session.call('model.add', 'foammesh')
        except Exception:                                # noqa: BLE001
            pass
        if not self._imported:
            self._model_blank = None    # DP-8164: a model built here
        self._imported = ()
        self._forget_stages()
        self._fields_key = None
        self._sizes_key = None
        self._automatic_key = None
        self._growth_key = None
        self._point_sizes_key = None
        self._entities_key = None
        self._page_key = None
        self._overrides_key = None
        text = str(error)
        if ': ' in text and text.split(': ', 1)[0].isidentifier():
            text = text.split(': ', 1)[1]
        raise actions.ActionRefusal(text) from error

    def _apply_stages(self, names) -> bool:
        """Play the stages in *names* that have not run on this model."""
        if not self._stage_on or self._session is None:
            return False
        todo = [name for name in names if name not in self._stage_done]
        if not todo:
            return False
        try:
            report = self._session.call('session.stage_apply', todo)
        except Exception as error:                       # noqa: BLE001
            self._stage_failed(error)
        self._stage_done.update(todo)
        self._take_stage_report(report)
        return True

    def apply_late_stages(self) -> bool:
        """The stages that follow the fields: the boundary layers, the
        periodic pairs, the recombination marks and automatic structuring.

        Then the Options-panel values are sent once more, because the batch
        run applies them after every stage ("last, so a value the user chose
        is the one Gmsh meshes with").
        """
        if (self._stage_on and self._session is not None
                and not self._stage_done & set(self.LATE_STAGES)):
            self._take_pick_snapshot()
        if not self._apply_stages(self.LATE_STAGES):
            return False
        self.apply_overrides(geometry=False)
        return True

    def _take_pick_snapshot(self) -> None:
        """DP-5710. Keep what a pick reads (the entity rows and
        ``geometry.vtp``) of the model before the late stages change it.

        The batch run makes the build steps and every pick-based control (the
        scopes, the curve, point, volume and entity controls) on the imported
        tags, before the boundary layers; the late stages add entities (the
        layer volumes) and can move the next OpenCASCADE tag, so the pickers
        must not offer the model the late stages leave.
        """
        self._pick_snapshot = None
        self._pick_snapshot = self._pick_state()

    def _pick_state(self) -> dict | None:
        """The entity rows and the picture of the model as it is."""
        from . import session_entities as entities
        from foammesh.support import temp_folders

        try:
            if self._pick_dir is None:
                self._pick_dir = str(temp_folders.make('picks'))
            folder = Path(self._pick_dir)
            if self.DOMAIN_STAGE in self._stage_done:
                folder /= 'domain'               # beside that of the bodies
                folder.mkdir(exist_ok=True)
            written = self._session.handover(str(folder), mesh=False,
                                             geometry=True)
            rows = entities.entity_rows(self._session)
        except Exception as error:                       # noqa: BLE001
            self.warnings.append(
                'the geometry the pickers show could not be kept before the '
                f'boundary layers and the other late stages: {error}')
            return None
        return {
            'rows': list(rows),
            'vtp': (written.get('geometry') or {}).get('host_path')}

    def tag_groups(self) -> dict:
        """Name the boundary surfaces and the volumes as physical groups the
        way the batch run does (``TaggingStage``), once per import.

        Not part of ``ensure_geometry``: a session mesh that is only
        inspected is not named, and the shared-name editor (GN4) owns the
        groups of a model the user edits. An export that wants the batch
        run's names asks for them here. Refused for a model the stages did
        not build (opened, built here, or a surface-mesh import).
        """
        with self._lock:
            self.ensure_geometry()
            if not self._stage_on:
                raise actions.ActionRefusal(
                    'the physical groups of the batch run are made for the '
                    'prepared CAD; this model was opened or built here, or is '
                    'a surface mesh')
            self._apply_stages(('groups',))
            return dict(self.stage_statistics.get('groups') or {})

    # -- Plan 48 GM3: the page controls, as the batch run applies them ------ #

    def page_intent(self) -> dict:
        """The job intent of the page controls, or ``{}`` when none is wired.

        ``{}`` also when they cannot be read: ``_unread`` then says why, no
        mesh is made (DP-8351), and a look at the model changes nothing that
        is on it. A file opened with no size typed has none to give, which is
        no fault of the page: it is meshed by the sizes it has.
        """
        self._unread = ''
        if self._intent is None:
            return {}
        try:
            intent = self._intent()
        except Exception as error:                       # noqa: BLE001
            text = f'the page controls could not be read: {error}'
            if text not in self.warnings:
                self.warnings.append(text)
            if not self._no_size_known(error):
                self._unread = str(error) or type(error).__name__
            return {}
        if hasattr(intent, 'to_dict'):
            intent = intent.to_dict()
        return dict(intent or {})

    def _no_size_known(self, error) -> bool:
        from .sizing import NoSizeKnown

        return isinstance(error, NoSizeKnown) and not self._geometry_paths()

    def ledger(self) -> list:
        """The requested-against-effective ledger of this session's passes.

        The same lines, in the batch run's shape, for the controls both paths
        apply (``execution.ledger_difference`` compares them).
        """
        return [*self._ledger_import, *self._ledger_page,
                *self._ledger_overrides, *self._ledger_stage,
                *self._ledger_netgen]

    def importer_rows(self, paths=None) -> tuple:
        from . import execution

        intent = self.page_intent()
        if self._unread:                 # the unit and the healing, at least
            intent = (self._look_job() or {}).get('intent') or {'healing': {}}
        if not intent:
            return ()
        sources = tuple(paths if paths is not None else self._imported)
        return execution.importer_option_rows(
            intent, tessellated=execution.sources_are_tessellated(sources))

    def _importer_key(self, paths) -> tuple:
        rows = tuple((r.control, r.name, r.value, r.requested)
                     for r in self.importer_rows(paths))
        return (rows, self._geometry_override_key())

    def _geometry_override_key(self) -> tuple:
        text = self._overrides() if self._overrides else ''
        try:
            mapping = stored_overrides(text)
        except catalogue.OptionRefusal:
            return ()
        return tuple(sorted((str(k), repr(v)) for k, v in mapping.items()
                            if str(k).startswith('Geometry.')))

    def _importer_changed(self, paths) -> bool:
        if self._import_key is None:
            return False
        key = self._importer_key(paths)
        return not self._unread and key != self._import_key

    def _set_row(self, row, ledger: list) -> None:
        """One option row: write, read back, record (the runner's set_*)."""
        from . import execution

        session = self._session
        if row.warning:
            self.warnings.append(row.warning)
        if not row.control:
            return              # a warning only; the ledger has no line for it
        if row.name is None:
            ledger.append(execution.ledger_entry(
                row.control, row.requested, row.effective,
                applied=row.applied, note=row.note))
            return
        if row.readback:
            effective = session.call('option.getNumber', row.name)
            ledger.append(execution.ledger_entry(
                row.control, row.requested, effective,
                applied=row.applied, note=row.note))
            return
        if row.storage == 'string':
            try:
                session.call('option.setString', row.name, str(row.value))
            except Exception:                            # noqa: BLE001
                # DP-60: an IGES reader is built only on first use; build it
                # on an empty model and ask again.
                self._prime_target_unit()
                session.call('option.setString', row.name, str(row.value))
            effective = session.call('option.getString', row.name)
        else:
            session.call('option.setNumber', row.name, float(row.value))
            effective = session.call('option.getNumber', row.name)
        requested = row.requested if row.requested is not None else row.value
        ledger.append(execution.ledger_entry(
            row.control, requested, effective, applied=row.applied,
            note=row.note))

    def _remember(self, name: str, storage: str = 'number') -> None:
        """Keep what Gmsh held for *name* before the first write to it."""
        if name in self._held_before or self._session is None:
            return
        try:
            self._held_before[name] = (storage, self._session.call(
                _GETTERS[storage], name))
        except Exception:                                # noqa: BLE001
            pass

    def _give_back(self, name: str) -> None:
        """Put an option the page or the Options list let go of back: to the
        value on the page when a page holds it (DP-9479), else to Gmsh's."""
        if self._session is None:
            return
        storage, value = self._page_values.get(
            name, self._held_before.get(name, (None, None)))
        if storage == 'color':
            self._session.call('option.setColor', name,
                               *[int(v) for v in value])
        elif storage == 'string':
            self._session.call('option.setString', name, str(value))
        elif storage == 'number':
            self._session.call('option.setNumber', name, float(value))

    def _lift_hold(self) -> None:
        """DP-9480. Let go of the options the automatic field holds at 0, so
        that what is written now is what they come back to; they are held
        again by :meth:`apply_automatic_field`."""
        if self._automatic_on and not self._hold_lifted:
            self._session.call('session.size_field_hold', on=False)
            self._hold_lifted = True

    def _hold_again(self) -> None:
        """Hold them, then let the Options list have the last word on them,
        as it has in a run."""
        self._session.call('session.size_field_hold', on=True)
        self._hold_lifted = False
        self._list_over_the_hold()

    def _list_over_the_hold(self) -> None:
        if any(name in HELD_BY_THE_FIELD for name in self._override_names):
            self._apply_override_rows(
                self._overrides() if self._overrides else '',
                geometry=False, only=HELD_BY_THE_FIELD)

    def _prime_target_unit(self) -> None:
        session = self._session
        directory = self.case_path / 'foammesh' / 'gmsh'
        directory.mkdir(parents=True, exist_ok=True)
        empty = directory / 'prime.iges'
        empty.write_bytes(b'')
        current = session.call('model.getCurrent')
        session.call('model.add', '__foammesh_occ_unit_prime__')
        try:
            try:
                session.call('model.occ.importShapes',
                             session.runtime_path(empty))
            except Exception:                            # noqa: BLE001
                pass
        finally:
            session.call('model.remove')
            session.call('model.setCurrent', current)

    def apply_importer_options(self, paths) -> list:
        """Importer options, applied BEFORE the import (batch order)."""
        rows = self.importer_rows(paths)
        self._ledger_import = []
        text = self._overrides() if self._overrides else ''
        for name in sorted(self._importer_names
                           - {key for key, _v in
                              self._geometry_override_key()}):
            self._give_back(name)
        for row in rows:
            self._set_row(row, self._ledger_import)
        self._importer_names = {
            name for name, _storage, _value in
            self._apply_override_rows(text, geometry=True)}
        self._import_key = self._importer_key(paths)
        return list(self._ledger_import)

    def apply_page_controls(self) -> list:
        """Threads, sizing, algorithms, optimisation, element order, recombine.

        Sent as the batch run sends them, once per change of the page values;
        an option the page stopped writing goes back to Gmsh's own default.
        """
        from . import execution

        intent = self.page_intent()
        if not intent or self._session is None:
            return list(self._ledger_page)
        rows = execution.page_option_rows(intent)
        recombine = bool((intent.get('algorithms') or {}).get('recombine'))
        key = (tuple((r.control, r.name, repr(r.value), repr(r.requested))
                     for r in rows), recombine)
        if key == self._page_key:
            return list(self._ledger_page)
        if (self._page_key is not None and self._page_key[1] and not recombine
                and self._imported and not self._reimporting):
            # Gmsh cannot take a surface's recombine mark back
            self._page_key = None
            if self._reimport('recombination was switched off'):
                return list(self._ledger_page)
        ledger: list = []
        names = set()
        self._lift_hold()
        self._page_values = {}
        for row in rows:
            if row.name and not row.readback:
                self._remember(row.name, row.storage)
                names.add(row.name)
            self._set_row(row, ledger)
            if row.name and not row.readback:
                self._page_values[row.name] = (row.storage, row.value)
        for name in sorted(self._page_names - names):
            self._give_back(name)
        if recombine and not self._stage_on:
            # (a staged model marks them in the recombination stage, after
            # the layers, as the batch run does)
            surfaces = [int(tag) for _dim, tag in
                        self._session.call('model.getEntities', 2) or ()]
            touched = 0
            for tag in surfaces:
                try:
                    self._session.call('model.mesh.setRecombine', 2, tag)
                    touched += 1
                except Exception as error:               # noqa: BLE001
                    self.warnings.append(
                        f'surface {tag} could not be marked for '
                        f'recombination: {error}')
            ledger.append(execution.ledger_entry(
                'gmsh/algorithms/recombine.surfaces', len(surfaces), touched,
                applied=bool(touched),
                note=f'{touched:,} of {len(surfaces):,} '
                     f'{"surface" if len(surfaces) == 1 else "surfaces"} '
                     'marked for recombination'))
        self._page_names = names
        self._ledger_page = ledger
        self._page_key = key
        # DP-9490. These went over what the Options list and the sizes at
        # points had set, so both are sent again after them.
        self._overrides_stale = True
        if self._point_sizes_key is not None:
            self._point_sizes_key = ''
        return list(ledger)

    def _reimport(self, why: str, *, late: bool = False,
                  domain: bool | None = None) -> bool:
        """Start the model again from the prepared geometry; False if it cannot.

        A model opened or built here has no prepared geometry to come back to,
        so the change waits (a warning) until that model is opened again.
        One built here that took the stages is built again (DP-8164).
        """
        if self._stage_on and not self._imported and not self._opened \
                and self._session is not None and self._only_built():
            self._build_again()
            self.ensure_geometry(late=late, domain=domain)
            return True
        if not self._imported or self._opened or self._session is None:
            self.warnings.append(
                f'{why}, but this model was opened or built here and Gmsh '
                'cannot re-read it from the prepared geometry; open it again '
                'to apply the change')
            return False
        self._reimporting = True
        try:
            self._session.call('clear')
            self._session.call('model.add', 'foammesh')
            self._imported, self._model_blank = (), True
            self._forget_stages()
            self._fields_key = None
            self._sizes_key = None
            self._automatic_key = None
            self._growth_key = None
            self._point_sizes_key = None
            self._entities_key = None
            self._page_key = None
            self._import_key = None
            self._overrides_key = None
        finally:
            self._reimporting = False
        # DP-5710: the caller's ensure_geometry decides whether the late
        # stages follow; a page control or a pick never applies them.
        self.ensure_geometry(late=late, domain=domain)
        return True

    def clear_model(self) -> dict:
        """File > Clear: the session's model is emptied and the controller
        forgets what it imported or opened (Plan 48 GM13, DP-4410).

        DP-8683. The session alone: the geometry of the case and the commands
        of Build solid stay, a run meshes them, and whoever next looks at the
        model, builds on it or meshes it has them all in it again.

        Returns the session's account of the empty model.
        """
        self.refuse_to_lose_the_model('clear')
        with self._lock:
            state = None
            if self._session is not None and self._session.alive:
                state = self._session.call('session.clear_model')
                self._session.lost = ''
            self._imported, self._model_blank = (), None
            self._model_left, self._emptied = '', True
            self._opened, self._opened_over = [], None
            self._structured = None
            self._forget_own_groups()
            self._forget_stages()
            self._loadedRunMeshKey = None
            self._fields_key = None
            self._sizes_key = None
            self._automatic_key = None
            self._growth_key = None
            self._point_sizes_key = None
            self._entities_key = None
            self._page_key = None
            self._overrides_key = None
            return state

    def said_of_a_clear(self) -> str:
        """DP-8683. What :meth:`clear_model` leaves in the case and what goes
        with the model, in words; ask before it."""
        from .execution import geometry_build_steps

        def count(number, one, many):
            return f'1 {one}' if number == 1 else f'{number} {many}'

        with self._lock:
            steps = len(geometry_build_steps(self.case_path))
            kept = (['the prepared geometry'] if self._geometry_paths()
                    else [])
            if steps:
                kept.append(count(steps, 'command of Build solid',
                                  'commands of Build solid'))
            gone = [Path(str(path)).name for path in self._opened]
            scripts = self.builder()._scripts_run()
            if scripts:
                gone.append(count(scripts, 'script run on it',
                                  'scripts run on it'))
            groups = len(self._own_groups().held)
            if groups:
                gone.append(count(groups, 'physical group made by hand',
                                  'physical groups made by hand'))
        said = ['Only the model in the Gmsh session was emptied.']
        if kept:
            said.append('The case keeps %s, and the model has that again '
                        'when it is next shown, built on or meshed.'
                        % ' and '.join(kept))
        if steps:
            said.append('Remove last command takes a command out of the '
                        'case.')
        if gone:
            said.append('Gone with the model: %s.' % ', '.join(gone))
        return ' '.join(said)

    def _forget_own_groups(self) -> None:
        """Another model, or none, is in the session: the groups a person
        made on the one before are gone.

        DP-8208. The built surfaces have the names of the build again: after
        File > Clear the table was empty and the run kept the names. A
        published mesh keeps those it was made with."""
        from . import geometry_build

        self._own_groups().forget()
        case = getattr(self, 'case_path', None)
        if case is None or not geometry_build.built_surface_rows(case):
            return
        try:
            geometry_build.refuse_while_meshed(case, 'patch names')
        except Exception as error:                       # noqa: BLE001
            if getattr(error, 'code', '') != 'task_locked':
                raise
            return
        geometry_build.follow_built_names(case, ())

    def apply_overrides(self, *, geometry: bool | None = None) -> tuple:
        """Send the stored Options-panel values, each checked first.

        ``geometry=True`` sends the ``Geometry.*`` rows only (they configure
        the importer, so they go before the import), ``False`` every other
        row, ``None`` all of them.
        """
        text = self._overrides() if self._overrides else ''
        return self._apply_override_rows(text, geometry=geometry)

    def _apply_override_rows(self, text, *, geometry: bool | None,
                             only=None) -> tuple:
        from . import execution

        try:
            rows, warnings = catalogue.resolve_overrides(
                stored_overrides(text))
        except catalogue.OptionRefusal as error:
            self.warnings.append(str(error))
            return ()
        self.warnings.extend(text for text in warnings
                             if text not in self.warnings)
        session = self._session
        sent = []
        # the ledger keeps the lines of the half this call does not redo
        if only is not None:
            rows = [row for row in rows if row[0] in only]
            again = {f'gmsh/options/{row[0]}' for row in rows}
            self._ledger_overrides = [e for e in self._ledger_overrides
                                      if e['control'] not in again]
        elif geometry is None:
            self._ledger_overrides = []
        else:
            self._ledger_overrides = [
                e for e in self._ledger_overrides
                if str(e['control']).startswith('gmsh/options/Geometry.')
                != bool(geometry)]
        for name, storage, value in rows:
            if geometry is not None and (
                    name.startswith('Geometry.') != bool(geometry)):
                continue
            control = f'gmsh/options/{name}'
            if name == export_writers.PIN_UNIT:
                # DP-6580. The model stays in metres, as in the batch run
                # (``GmshRun.hold_model_in_metres``): every size the page
                # sends is in metres. The unit is the written files' unit.
                effective = session.call('option.getString', name)
                self._ledger_overrides.append(execution.ledger_entry(
                    control, value, effective, matched=True,
                    note=export_writers.UNIT_HELD_NOTE % {'unit': value}))
                sent.append((name, storage, value))
                continue
            self._remember(name, storage)
            try:
                if storage == 'color':
                    session.call('option.setColor', name,
                                 *[int(v) for v in value])
                    effective = list(session.call('option.getColor', name))
                    requested = list(value)
                elif storage == 'string':
                    session.call('option.setString', name, value)
                    effective = session.call('option.getString', name)
                    requested = value
                else:
                    session.call('option.setNumber', name, float(value))
                    effective = session.call('option.getNumber', name)
                    requested = value
                self._ledger_overrides.append(execution.ledger_entry(
                    control, requested, effective))
            except Exception as error:                   # noqa: BLE001
                self._ledger_overrides.append(execution.ledger_entry(
                    control, value, None, applied=False, note=str(error)))
                self.warnings.append(
                    f'option {name} could not be set to {value!r}: {error}')
            sent.append((name, storage, value))
        return tuple(sent)

    def apply_overrides_if_changed(self) -> tuple:
        """The Options-panel values, re-sent when the stored text changed.

        An option the panel no longer lists goes back to the value on the
        page, or to Gmsh's own default; a ``Geometry.*`` change after the import re-imports (see
        :meth:`ensure_geometry`), the others apply now.
        """
        text = self._overrides() if self._overrides else ''
        # DP-6546: a changed saved default re-sends too, as a changed text does
        key = (text, _startup_key())
        if key == self._overrides_key and not self._overrides_stale:
            return ()
        if (key == self._overrides_key and not self._override_names):
            self._overrides_stale = False
            return ()                                       # nothing listed
        self._overrides_key, self._overrides_stale = key, False
        self._lift_hold()
        sent = self._apply_override_rows(text, geometry=False)
        self._override_rows = tuple(
            (name, repr(value)) for name, _storage, value in sent)
        names = {name for name, _storage, _value in sent}
        for name in sorted(self._override_names - names):
            self._give_back(name)
        self._override_names = names
        return sent

    def sample_field(self, name: str, dim: int = 2, limit: int = 20000,
                     rows=None) -> dict:
        """Sample one field of the resident session.

        Plan 48 GM8. The fields are applied to the model first: the stored
        ones, or *rows*, those the page holds unsaved (DP-8341). A mesh on
        the model stays.
        """
        with self._lock, self._reading_rows(rows):
            self.page_intent()
            self.ensure_geometry(late=not self._unread)
            self.apply_fields()
            return self._session.call(
                'session.field_visualize', name=name, dim=dim, limit=limit)

    @contextlib.contextmanager
    def _reading_rows(self, rows):
        """Read the size fields from *rows* for a look, not from the project;
        the project's are on the model again after it, and its mesh stays."""
        stored, self._looking = self._fields, True
        applied = self._fields_key
        try:
            if rows is None or stored is None:
                yield
                return
            nodes = stored(rows)                # refused here, in its words
            self._fields = lambda: nodes
            yield
        finally:
            self._fields = stored
            try:
                if rows is not None and self._session is not None \
                        and self._fields_key != applied:
                    self._apply_fields()
                    if applied is None \
                            and self._fields_key == repr(('min', [])):
                        self._fields_key = None      # as before the look
            finally:
                self._looking = False

    #: DP-8341. True while the size fields are only looked at: a model with
    #: boundary layers is not started again for that, and the fields it was
    #: started with are kept in mind, so that the next pass does it.
    _looking = False
    _laid_key = None

    def apply_fields(self) -> dict:
        """The stored size fields and the sizes at points, on the model."""
        self.apply_automatic_field()
        self.apply_domain_growth()
        self.apply_table_sizes()
        result = self._apply_fields()
        # The batch order (GmshRun.execute): the structuring option and the
        # curve controls, then the sizes at points -- which outrank the
        # end-point size a curve control gave -- then the volume controls.
        self._apply_stages(('structuring_options', 'curve_controls'))
        self.apply_point_sizes()
        self._apply_stages(('volume_controls',))
        self.apply_entity_controls()
        return result

    def apply_automatic_field(self) -> dict:
        """Plan 41 GN25f. The saved size field as the background field.

        While ``sizeField/useAsBackground`` is on the session holds
        ``MeshSizeFromPoints``, ``MeshSizeFromCurvature`` and
        ``MeshSizeExtendFromBoundary`` at 0 and combines the field with the
        user's own fields; switched off, the three options come back. A field
        that is on and cannot be used refuses the run (it is never ignored).
        """
        if self._session is None:
            return {}
        from foammesh.core.sizing.background import AutomaticFieldRefusal
        intent = self.page_intent()
        if self._unread:
            return {}
        try:
            # DP-8083. Without a window the job says it, as it says the run.
            wanted = (self._automatic() if self._automatic is not None
                      else intent.get('automaticField'))
        except AutomaticFieldRefusal as error:
            raise actions.ActionRefusal(str(error)) from None
        if not wanted and self._automatic is None and not self._automatic_on:
            return {}
        directory = (wanted or {}).get('directory')
        key = (directory, (wanted or {}).get('key'))
        if key == self._automatic_key and (bool(directory) == self._automatic_on):
            if self._automatic_on and self._hold_lifted:
                self._hold_again()
            return {}
        if directory:
            directory = self._session.runtime_path(directory)
            result = self._session.call('session.size_field',
                                        directory=str(directory),
                                        octree=bool(wanted.get('octree')))
            self._automatic_on, self._hold_lifted = True, False
            self._list_over_the_hold()
        elif self._automatic_on:
            result = self._session.call('session.size_field_off')
            self._automatic_on = self._hold_lifted = False
        else:
            result = {}
        self._automatic_key = key
        return result

    def apply_table_sizes(self) -> dict:
        """DP-8083. The size rows and the sizes on surfaces, as the job of a
        run has them.

        MEASURED live: a surface set to 5 mm was meshed at the target size
        step by step (66 triangles, 846 in the run), and nothing said so.
        A model opened or built here does not hold the prepared surfaces and
        regions, so a size set on one of those is named and left out.
        """
        if self._session is None:
            return {}
        intent = self.page_intent()
        if self._unread:
            return {}
        plan = dict(intent.get('sizeFields') or {})
        # DP-8420: said again below while it holds; not once the prepared
        # geometry is back.
        self._standing = dict(self._standing, sizes=())
        if not self._stage_on:
            from .size_fields import ANALYTIC_KINDS

            rows = list(plan.get('fields') or ())
            plan['fields'] = [row for row in rows
                              if row.get('fieldType') in ANALYTIC_KINDS]
            left = [str(row.get('name')) for row in (
                *(row for row in rows if row not in plan['fields']),
                *(intent.get('curveControls') or ()),
                *(intent.get('volumeControls') or ()))]
            if left and self._job is not None:
                text = ('these sizes are set on the prepared geometry, which '
                        'is not in this model, so they are not used here: '
                        + names_text(map(repr, left)))
                self._standing['sizes'] = (text,)
                if text not in self.warnings:
                    self.warnings.append(text)
        key = repr(plan.get('fields') or [])
        if key == self._sizes_key or (
                not plan.get('fields') and self._sizes_key is None):
            return {}
        if self._size_fields_before_layers():
            return {}
        try:
            report = self._session.call('session.table_sizes', plan)
        except Exception as error:                       # noqa: BLE001
            if self._stage_on:
                self._stage_failed(error)
            raise actions.ActionRefusal(str(error)) from error
        self._sizes_key = key
        self._take_stage_report(report)
        return report

    def apply_domain_growth(self) -> dict:
        """DP-7715. How cells grow from the bodies to an outer domain."""
        if self._session is None:
            return {}
        growth = self.page_intent().get('domainGrowth') or {}
        if self._unread:
            return {}
        key = repr(sorted(growth.items()))
        if key == self._growth_key or (
                not growth and self._growth_key is None):
            return {}
        result = self._session.call('session.domain_growth', growth=growth)
        self._growth_key = key
        return result

    def apply_entity_controls(self) -> dict:
        """Plan 41 GN9. Send the embedded entities and per-entity constraints.

        Gmsh has no call that takes a constraint back, so a list that differs
        from the one already applied makes the model start again from the
        imported geometry (the mesh is cleared with it) before the new list is
        applied. A model opened or built here cannot be re-imported: the change
        is then a warning and applies after the model is opened again.
        A list Gmsh refuses is an ActionRefusal that names the row.
        """
        if (self._entities is None or self._session is None
                or self._reimporting):
            return {}
        from . import entity_controls as entity
        try:
            ops = self._entities()
        except entity.EntityRefusal as error:
            self.warnings.append(str(error))
            return {}
        key = repr(ops)
        if key == self._entities_key:
            return {}
        if not ops and self._entities_key is None:
            return {}
        if self._entities_key is not None:
            if not self._imported:
                self.warnings.append(
                    'the entity controls changed after they were applied; '
                    'Gmsh cannot take a constraint back from a model that '
                    'was opened or built here, so open it again to apply '
                    'the new list')
                return {}
            self._reimporting = True
            try:
                self._session.call('clear')
                self._session.call('model.add', 'foammesh')
                self._imported, self._model_blank = (), True
                self._forget_stages()
                self._entities_key = None
                self._fields_key = None
                self._sizes_key = None
                self._automatic_key = None
                self._growth_key = None
                self._point_sizes_key = None
                self.ensure_geometry(late=False)
            finally:
                self._reimporting = False
            return self.apply_entity_controls()
        try:
            result = entity.apply_to_session(self._session.call, ops)
        except ValueError as error:
            raise actions.ActionRefusal(str(error)) from error
        if self._stage_on:
            self._session.call('session.stage_entity_controls', list(ops))
        self._entities_key = key
        return result

    def apply_point_sizes(self) -> dict:
        """Plan 41 GN7. Send the stored sizes at picked points.

        The session resets the points it sized before and sets the new ones,
        so a row removed on the page stops applying. A refused row is a
        warning and sets nothing.
        """
        if self._point_sizes is None or self._session is None:
            return {}
        from . import point_sizes as points
        try:
            rows = self._point_sizes()
        except points.PointSizeRefusal as error:
            self.warnings.append(str(error))
            return {}
        key = repr(rows)
        if key == self._point_sizes_key:
            return {}
        if not rows and self._point_sizes_key is None:
            return {}
        result = self._session.call('session.point_sizes', rows)
        self._point_sizes_key = key
        for item in (result or {}).get('applied', ()):
            if item.get('limited'):                             # DP-8917
                self.warnings.append(
                    f'point size {item["name"]!r}: {item["limited"]}')
        for item in (result or {}).get('skipped', ()):
            self.warnings.append(
                f'point size {item["name"]!r} was skipped: {item["reason"]}')
        return result

    def _size_fields_before_layers(self) -> bool:
        """DP-8133. The changed size fields on a model whose boundary layers
        are grown: it starts again, and they are set before the layers.

        They name the patches as they were drawn. MEASURED on Gmsh 4.15.2: a
        distance to a patch the layers rebuilt was taken from somewhere else
        (380 triangles there for 1,722), as Gmsh knows where the new patch is
        only once the layer is meshed."""
        return self._layers_on_model() and self._reimport(
            'the size fields changed')

    def _apply_fields(self) -> dict:
        """Plan 41 GN6. Build the size fields the user made on the model.

        A stored row the catalogue refuses is a warning and builds nothing,
        so a look at the model goes on; a pass is refused
        (:meth:`_refuse_unreadable_rows`).
        """
        if self._fields is None or self._session is None:
            return {}
        from . import field_catalogue as fields
        try:
            nodes = self._fields()
        except fields.FieldRefusal as error:
            self.warnings.append(str(error))
            return {}
        combiner = self._field_combiner()
        key = repr((combiner, nodes))
        if key == self._fields_key:
            return {}
        if not nodes and combiner == 'min' and self._fields_key is None:
            return {}
        looking = self._looking and self._layers_on_model()
        if not looking and self._size_fields_before_layers():
            return {}
        result = self._session.call(
            'session.fields', nodes, combiner=combiner)
        self._fields_key, self._combined_by = key, combiner
        if not looking:
            self._laid_key = key
        elif key != (self._laid_key or repr(('min', []))):
            self._fields_key = 'looked at ' + key
        if isinstance(result, dict) and result.get('stages'):
            self._take_stage_report(result['stages'])
        return result

    #: How the fields on the model combine.
    _combined_by = 'min'

    def _field_combiner(self) -> str:
        """How the background fields combine: the page's choice, as the
        batch run's ``assemble_background_field`` reads it."""
        sizing = self.page_intent().get('sizing') or {}
        if self._unread and self._fields_key:
            return self._combined_by
        return str(sizing.get('fieldCombiner') or 'min').lower()

    def preview_fields(self, dim: int = 2, limit: int = 20000,
                       rows=None) -> dict:
        """Sizes the background field gives, read where Gmsh asks for them;
        with a mesh on the model, at its nodes. *rows* as in
        :meth:`sample_field`.

        Refused (``ActionRefusal``) for a background with directions on a
        model with a mesh.
        """
        with self._lock, self._reading_rows(rows):
            self.ensure_geometry(late=False)
            self.apply_fields()
            try:
                return self._session.call('session.field_preview', dim=dim,
                                          limit=limit)
            except Exception as error:               # noqa: BLE001
                text = str(error)
                if 'mesh_exists' in text:
                    raise actions.ActionRefusal(
                        'delete the mesh first (Delete mesh on the Mesh '
                        'page): the preview meshes the model with the '
                        'fields alone')                         from None
                raise

    # -- the actions ------------------------------------------------------ #

    PASSES = {'generate1d': 1, 'generate2d': 2, 'generate3d': 3,
              'generate_all': 3}
    #: Options that say nothing about the edges and surfaces of a mesh: a
    #: change of one of them leaves the mesh made so far in place.
    VOLUME_OPTIONS = ('Mesh.Algorithm3D', 'Mesh.ElementOrder',
                      'Mesh.HighOrder', 'Mesh.MaxNumThreads', 'Mesh.Optimize',
                      'Mesh.QualityType', 'Mesh.SecondOrder')

    def _halved(self, action_id='generate2d') -> dict:
        """DP-8455. "Split quadrangles" on the page: no option of Gmsh, but a
        call between the surface and the volume pass."""
        algorithms = self.page_intent().get('algorithms') or {}
        return {'halve': True} if algorithms.get('splitQuadrangles') and (
            action_id in self.PASSES or action_id == 'regenerate') else {}

    def _mesh_settings(self) -> tuple:
        """DP-7727. The settings the edges and surfaces are meshed with.

        Gmsh keeps the edges it has when a size is changed, so a pass after a
        change starts from the edges again: two sizes were mixed otherwise,
        and nothing said so.
        """
        def matters(name):
            return str(name or '').startswith('Mesh.') \
                and not str(name).startswith(self.VOLUME_OPTIONS)

        page = getattr(self, '_page_key', None) or ((), False)
        return (tuple(row for row in page[0] if matters(row[1])), page[1],
                tuple(row for row in getattr(self, '_override_rows', ())
                      if matters(row[0])),
                getattr(self, '_fields_key', None),
                getattr(self, '_sizes_key', None),
                getattr(self, '_growth_key', None),
                getattr(self, '_automatic_key', None),
                getattr(self, '_point_sizes_key', None),
                repr(self._structured or []), bool(self._halved()))

    def _remakes_layers(self, action_id, values) -> int:
        """DP-8787. Up to which dimension "Regenerate affected" meshes a
        model with layers anew, as a pass does; 0 for everything else."""
        if action_id != 'regenerate' or not (
                self._stage_on and self._layers_on_model()):
            return 0
        try:
            dim = int((values or {}).get('dim', 3))
        except (TypeError, ValueError):
            return 0                            # refused by the action
        return dim if dim > 1 else 0

    def _refuse_unreadable_rows(self) -> None:
        """DP-8282. Rows no run would take, in the run's words.

        MEASURED: with the expression ``sqrt(x`` as background a 2D pass
        made 274 nodes for 8,748 and said ok, as the rows were left out.
        DP-8335: a field no pass of this algorithm uses is named, as a run
        names it.
        """
        from . import entity_controls, field_catalogue, point_sizes
        said = []
        for title, read, refusal in (
                ('size fields', self._fields, field_catalogue.FieldRefusal),
                ('point sizes', self._point_sizes,
                 point_sizes.PointSizeRefusal),
                ('entity controls', self._entities,
                 entity_controls.EntityRefusal)):
            try:
                if read is not None:
                    said.extend(getattr(read(), 'warnings', ()))
            except refusal as error:
                raise actions.ActionRefusal(
                    f'Gmsh {title}: {error}') from None
        self._standing = dict(self._standing, rows=tuple(said))

    def _tell_warnings(self, stage, before: int, whole=False) -> None:
        """DP-8331. What was warned of during a step, and for a pass what
        still holds for the model it meshed, in the notes of the step."""
        said = self.warnings[before:]
        if whole or stage.action in self.PASSES:
            for texts in self._standing.values():
                said.extend(texts)
        if self._automatic_on:                                      # DP-9609
            from .field_catalogue import with_the_field_of_foammesh
            said = with_the_field_of_foammesh(said)
        stage.notes = tuple(dict.fromkeys((*stage.notes, *said)))

    def run(self, action_id: str, values: dict | None = None, *,
            timeout: float | None = None,
            time_limit: float | None = None) -> actions.Stage:
        """Run one action; the stage is recorded whether it worked or not.

        *time_limit* (Plan 48 TL) overrides, for this call, the limit of the
        Gmsh call that can hang (plugin, cross field, createTopology,
        Reclassify 2D); 0 means none.
        """
        limits = self._limit_table()
        if time_limit is not None:
            kind = actions.ACTION_LIMIT_KIND.get(action_id)
            if kind is not None:
                limits = dict(limits, **{kind: self._limit(kind, time_limit)})
        if action_id == 'quad_layout' and 'timeout' not in (values or {}):
            values = dict(values or {}, timeout=actions.limit_for(
                'cross_field', limits))
        with self._lock:
            warned = len(self.warnings)
            if action_id in self.PASSES:
                self._refuse_unreadable_rows()
                self.ensure_geometry()
            else:
                # DP-9298. After a Generate the mesh is on screen but not in
                # the session: read it, as Plugins and Export do (DP-7169).
                self.load_accepted_mesh_if_empty()
            if action_id not in self.PASSES and (
                    self._session is None or not self._session.alive):
                stage = actions.Stage(action_id, actions.action(
                    action_id).title, ok=False,
                    error='there is no mesh yet; generate one first, or run '
                          'the 1D, 2D and 3D steps')
                self.timeline.add(stage)
                self._notify(stage)
                return stage
            # DP-8787. With layers "Regenerate affected" is a pass over all.
            layered = self._remakes_layers(action_id, values)
            volume = layered == 3 or action_id in (
                'generate3d', 'generate_all')
            again, afresh = {}, False
            facets = self.PASSES.get(action_id, 0) > 1 and (
                bool(getattr(self, '_opened', None))
                or surface.is_tessellated(getattr(self, '_imported', ())))
            if action_id in self.PASSES:
                settings = self._mesh_settings()
                changed = settings != getattr(self, '_meshed_with', None)
                if changed:
                    # what a pass that fails leaves is made with neither
                    self._meshed_with = None
                    again = {'again': True}
                    self._accept = self._accept_round
                    if self._not_round != 'cut':        # no size changes that
                        self._not_round = False
                if changed and self._fitted_layers:
                    # what fits depends on the sizes: from the full height
                    self._fitted_layers = None
                    afresh = self._reimport('a mesh setting changed',
                                            late=True)
                if getattr(self, '_guided', False) and (
                        changed or self.PASSES[action_id]
                        <= actions.meshed_dimension(self._session.state())):
                    # MEASURED (4.15.2): the guiding field of Packing of
                    # parallelograms and Quasi-structured quad stays the
                    # background field, at the old size, and a second pass of
                    # the same dimension makes another mesh or ends Gmsh. The
                    # model starts again without them.
                    self._guided = False
                    afresh = self._reimport(
                        'a mesh setting changed' if changed
                        else 'the mesh is made again', late=True) and changed
                if facets and not self._unmeshed and self._stage_on \
                        and not self._opened and (
                            changed or not volume
                            or self._only_pass != 2
                            # DP-8326: the mesh of that 2D was deleted
                            or actions.meshed_dimension(
                                self._session.state()) < 2) \
                        and not self._edits_by_hand(volume):
                    # DP-8263. Gmsh meshes facets again in every pass, and
                    # what was there before changes how: 1,492 triangles on a
                    # ball in a run, 1,502 after a 1D. The pass starts from
                    # the triangles as they were read, as a run does.
                    afresh = self._reimport(
                        'a mesh setting changed' if changed
                        else 'the mesh is made again', late=True) and changed
            missing = self._missing_volume(action_id) if volume else ''
            if missing:
                stage = actions.Stage(
                    action_id, actions.action(action_id).title, ok=False,
                    error=missing)
                self.timeline.add(stage)
                self._notify(stage)
                return stage
            held = self._hold_netgen_off() if volume else None
            centres = False

            def once(again, accept):
                fresh, self._unmeshed = self._unmeshed, False
                if action_id in self.PASSES:
                    self._only_pass = fresh and self.PASSES[action_id]
                # DP-8787: with thinner layers the model is there without a
                # mesh, of which nothing can be made again: the pass alone.
                plain = layered and refitted
                try:
                    stage = actions.run(
                        self._session, f'generate{layered}d' if plain
                        else action_id, {} if plain else values,
                        timeline=self.timeline, timeout=timeout,
                        limits=limits, **again, **accept,
                        **self._halved(action_id))
                finally:
                    if plain:               # its row, failed or not
                        row = self.timeline.stages[-1]
                        row.action = action_id
                        row.title = actions.action(action_id).title
                if fresh:
                    # The edges of an STL just read are no mesh made before.
                    stage.notes = tuple(
                        note for note in stage.notes
                        if note != actions.REMADE_NOTES['edges'])
                return stage

            refitted = False

            def play(**accept):
                nonlocal refitted
                more = {} if refitted else again
                while True:
                    try:
                        stage = once(more, accept)
                        break
                    except Exception as error:           # noqa: BLE001
                        if self._explain_layer_extrusion(action_id, error):
                            raise
                        notes = (self._refit_layers(action_id, error,
                                                    not refitted)
                                 if action_id in self.PASSES or layered
                                 else None)
                        if notes is None:
                            raise
                        if volume and held is not None:
                            self._hold_netgen_off()
                        more, refitted = {}, True
                return stage

            def play_all():
                return self._mesh_facets(play, volume) if facets else play()

            try:
                while True:
                    centres = volume and self._hold_centre_split()
                    stage = play_all()
                    if stage.ok and action_id in ('generate2d', 'generate3d',
                                                  'generate_all'):
                        self._refuse_empty_bipartite_recombination(stage)
                    if stage.ok and (layered or action_id in self.PASSES):
                        self._refuse_no_mesh(stage, volume)
                    if not (stage.ok and volume):
                        break
                    before = len(getattr(self.timeline, 'stages', ()) or ())
                    passes = self._explicit_netgen_passes(timeout)
                    if centres:
                        self._split_about_centres(timeout)
                        centres = False
                    if passes:
                        self._after_netgen_passes(stage, before)
                    if self._refuse_layers_as_grown(
                            stage, before - 1, not refitted) is None:
                        self._mend_poor_cells(stage)
                        break
                    refitted = True
                    if held is not None:
                        self._hold_netgen_off()
            except Exception as error:                   # noqa: BLE001
                explained = self._explain_layer_extrusion(action_id, error)
                if explained is None:
                    raise
                raise RuntimeError(explained) from error
            finally:
                self._give_netgen_back(held)
                if centres:
                    self._centre_split_option(BARYCENTRIC)
            if self._surface_faults.get('stopped'):
                self._meshed_with = settings
            if stage.ok and action_id in self.PASSES:
                self._meshed_with = settings
                self._guided = any(answer.get('guided')
                                   for answer in stage.results)
                if afresh:
                    stage.notes += (actions.REMADE_NOTES['edges'],)
            told = self.told_of_groups()
            if told:
                stage.notes = (*stage.notes, told)
            if stage.ok:
                self._tell_warnings(stage, warned, bool(layered))
        self._notify(stage)
        return stage

    # -- DP-8002: a poor surface mesh of imported triangles ---------------- #

    _unmeshed = False                    # imported, and no pass since
    _only_pass = 0                       # the one pass since the import
    _round = _not_round = False
    _accept = _accept_round = 0
    _surface_faults: dict = {}

    def _new_surface(self, paths) -> None:
        """The geometry is another one: nothing is known of its surface."""
        self._surface_on = surface.files(paths)
        #: Import it in round patches; they were tried and do not help.
        self._round = self._not_round = False
        #: The long thin triangles a volume pass takes (-1: any number), and
        #: how many it took when the patches were made round.
        self._accept = self._accept_round = 0

    @staticmethod
    def _in_round_patches(job):
        intent = dict(job.get('intent') or {})
        healing = dict(intent.get('healing') or {})
        if healing.get('keepTessellation'):
            return job
        intent['healing'] = dict(healing, roundPatches=True)
        return dict(job, intent=intent)

    def _patches_kept_by(self, volume) -> dict:
        """Why other patches cannot be made: ``rows``, ``edits``, ``opened``
        (:func:`.session_surface.kept_note`); empty when they can."""
        if self._opened or not self._stage_on:
            return {'opened': True}
        if self._is_round():
            return {}
        rows = surface.rows_by_number(self._stage_job(self._imported),
                                      self.case_path)
        if rows:
            return {'rows': rows}
        if self._structured or self.structured_directly:
            return {'edits': 'the structured rows'}
        edits = self._edits_by_hand(volume)
        return {'edits': edits} if edits else {}

    def _edits_by_hand(self, volume) -> str:
        """What was put on the model by hand since it was read, or ``''``
        (:func:`.session_surface.edits_by_number`)."""
        from .session import read_op_log

        entries = read_op_log(self.case_path)
        own = set()
        if any(entry.get('op') == 'model.addPhysicalGroup'
               for entry in entries):
            from . import shared_names
            seeded = {(2, link.get('tag')) for link in
                      shared_names.load_links(self.case_path).values()}
            own = {str(group['name']) for group in (
                self._session.call('session.physical_groups') or {}).get(
                    'groups') or ()
                if (int(group['dim']), int(group['tag'])) not in seeded}
        return surface.edits_by_number(entries, own, volume)

    def _is_round(self) -> bool:
        """Whether the model is in round patches, also for a stored row that
        was made on them (``GmshRun.rows_are_on_round_patches``)."""
        return self._round or bool((self.stage_statistics.get(
            'classification') or {}).get('roundPatches'))

    def _mesh_facets(self, play, volume):
        """One pass over imported triangles, as a run makes it.

        A surface with long thin triangles or inverted elements is meshed
        again in round patches, and before the volume is. Where that cannot
        be, or does not help, the pass says so; a volume pass stops the first
        time it does.
        """
        began, rows = time.monotonic(), len(self.timeline.stages)
        kept = self._patches_kept_by(volume)
        first = stage = play(accept=self._accept)
        faults = surface.faults_of(stage)
        if stage.ok and self._over(faults) and not (
                kept or self._is_round() or self._not_round):
            stage, note = self._in_rounder_patches(play, faults)
            faults = surface.faults_of(stage)
            del self.timeline.stages[rows:-1]
            stage.before = first.before
            stage.seconds = time.monotonic() - began
            if note:
                stage.notes = (*stage.notes, note)
        self._surface_faults = faults
        if stage.ok and self._over(faults):
            note = surface.kept_note(faults, **kept)
            self._accept = -1                       # it has been said
            if faults.get('stopped'):
                stage.ok = False
                stage.error = surface.stopped_text(note, faults)
            else:
                stage.notes = (*stage.notes, note)
        return stage

    def _over(self, faults) -> bool:
        return bool(faults.get('invalid')) or (
            surface.poor_count(faults) > self._accept >= 0)

    def _in_rounder_patches(self, play, faults) -> tuple:
        """``(stage, note)`` of the pass made again in round patches, or on
        the patches it had, without a note, where those are no better."""
        why = surface.problem(faults)
        self._session.call('logger.write', f'FoamMesh: {why}; it is meshed '
                           'again in rounder patches', 'warning')
        # A run takes as many as there were, any number for an invalid one.
        accept = -1 if faults.get('invalid') else surface.poor_count(faults)
        self._round = True
        try:
            self._reimport(why, late=True)
            if self._round:
                self._accept = accept
                stage = play(accept=accept)
                left = surface.faults_of(stage)
                if stage.ok and not self._over(left):
                    self._accept_round = accept
                    return stage, surface.remeshed_note(faults, left)
        except Exception as error:                       # noqa: BLE001
            if not self._session.alive:
                # A person who ends it may have it tried again.
                self._round = False
                self._not_round = 'cancel' not in str(error).lower()
                raise
        self._round, self._accept = False, 0
        self._not_round = self._not_round or True
        # The patches it had: imported again, unless they are what is there.
        self.ensure_geometry()
        return play(accept=0), ''

    def surface_doubt(self) -> str:
        """Why the mesh in the session may fail its check, or ``''``."""
        return surface.doubt(self._surface_faults)

    #: DP-7188. What Gmsh says when a boundary-layer volume cannot be
    #: extruded from the surface mesh in place.
    EXTRUDED_VERTEX = 'Could not find extruded vertex'

    def _explain_layer_extrusion(self, action_id: str, error) -> str | None:
        """DP-7188. The volume pass of a layered model, after a 2D made in a
        step of its own, ended in Gmsh's "Could not find extruded vertex".

        MEASURED in the manual round (lane G4, ERE-5, sphere.step, Boundary
        layers on, defaults): 1D, then 2D (350 nodes, 706 elements), then 3D
        answered only "mesh.generate: Exception: Could not find extruded
        vertex (0.0342, -0.0645, -0.2339)", while Generate & Proceed meshed
        the same case. The batch run meshes the surfaces and the volume in
        one go; the stepped 3D meshes the volumes on a surface mesh made by
        an earlier call, and the boundary-layer stack Gmsh extrudes then
        does not land on it. The error now says which route works. The
        stage on the timeline carries the same words.
        """
        text = str(error)
        if action_id not in ('generate3d', 'generate_all') \
                or self.EXTRUDED_VERTEX not in text:
            return None
        explained = (
            'Gmsh could not extrude the boundary layer onto the surface mesh '
            'made in an earlier step (' + text.split(': ')[-1].strip()
            + '). With boundary layers on, mesh the surfaces and the volume '
            'in one pass: use Generate & Proceed, or Delete mesh and run 3D '
            'without a 1D or 2D step first.')
        stages = getattr(getattr(self, 'timeline', None), 'stages', None)
        if stages and stages[-1].action == action_id and not stages[-1].ok:
            stages[-1].error = explained
        return explained

    NO_MESH = ('no mesh was made: the Gmsh model is empty. Import a file, '
               'build a solid or open a script that has geometry in it')
    NO_NODES = ('no mesh was made: Gmsh ended the pass without a node. Its '
                'messages are in the console')

    NO_CELLS = ('no volume mesh was made: Gmsh ended the pass without a cell. '
                'Its messages are in the console')

    NO_VOLUME = ('no volume mesh can be made: the model has surfaces but no '
                 'volume. ')
    VOLUME_TAKEN = ('Reclassify 2D (subset) took it away. Run 2D, which '
                    'starts from the imported geometry again, and then 3D')
    MAKE_VOLUME = ('Make a volume of the surfaces first, or run 2D for the '
                   'surface mesh')

    def _missing_volume(self, action_id) -> str:
        """DP-8337. Why this pass can make no cell, or ``''``. MEASURED: 3D
        said "ok" there, and had taken the surface mesh away."""
        from .session import read_op_log

        held = (self._session.state() or {}).get('entities') or {}
        if held.get('3') or not held.get('2'):
            return ''
        taken = False
        for entry in read_op_log(self.case_path):
            if entry.get('op') == 'session.stage_import':
                taken = False
            elif entry.get('op') == 'session.reclassify_subset':
                taken = True
        if taken and not self._opened:
            return self.NO_VOLUME + self.VOLUME_TAKEN
        # All meshes what there is; 3D asks for the volume.
        return (self.NO_VOLUME + self.MAKE_VOLUME
                if action_id == 'generate3d' else '')

    def _refuse_no_mesh(self, stage, volume=False) -> None:
        """DP-8042. MEASURED: a pass over an empty model said "ok"."""
        after = stage.after or {}
        elements = after.get('elements') or {}
        if after.get('nodes') or any(elements.values()):
            if volume and elements.get('3') == 0 and (
                    self._session.state().get('entities') or {}).get('3'):
                stage.ok, stage.error = False, self.NO_CELLS
            return
        entities = (self._session.state() or {}).get('entities')
        if entities is None:
            return                                  # nothing is known of it
        stage.ok, stage.error = False, (
            self.NO_NODES if any(entities.values()) else self.NO_MESH)

    BIPARTITE_EMPTY = (
        'Mesh.RecombinationAlgorithm 4 (bipartite labelling) left no surface '
        'element on this Gmsh (4.15.2): it reports the quadrangles it made and '
        'then removes the surface mesh. Choose simple, blossom, simple '
        'full-quad or blossom full-quad (0-3) instead.')

    def _refuse_empty_bipartite_recombination(self, stage) -> bool:
        """Plan 48 FIX3 (DP-2964): the batch run's message, for the session.

        Option 4 is allowed (decision D4) but leaves no 2D element on 4.15.2.
        The stage is marked failed with the reason in words about the setting,
        instead of passing with an empty surface mesh.
        """
        try:
            algorithm = int(self._session.call(
                'option.getNumber', 'Mesh.RecombinationAlgorithm') or 0)
            if algorithm != 4:
                return False
            state = self._session.state()
        except Exception:                                # noqa: BLE001
            return False
        if int((state.get('elements') or {}).get('2', 0) or 0) > 0:
            return False
        if not int(state.get('nodes') or 0):
            return False
        stage.ok, stage.error = False, self.BIPARTITE_EMPTY
        return True

    #: DP-6545. The batch run's words (``stages/roles.py``
    #: ``NETGEN_EMBEDDED_NOTE``), so both paths say the same thing.
    NETGEN_EMBEDDED_NOTE = (
        'the Netgen optimiser was not run: a point, curve or surface is '
        'embedded in a volume of this model, and Gmsh 4.15.2 crashes '
        "optimising such a volume with Netgen. Gmsh's own optimiser ran.")

    def embeds_role_sheets(self) -> bool:
        """DP-6545. Whether this project embeds an internal face or a baffle.

        The batch run's ``RolesStage.embeds_role_sheets`` asks the job's
        ``surfaceIntent``; the session's import embeds the same sheets
        (``stages/geometry.py`` ``embed_role_sheets``) from the same
        derivation, so the page intent is asked the same question.
        """
        intent = self.page_intent()
        return (intent_embeds_role_sheets(intent)
                or intent_embeds_in_a_volume(intent)
                or bool(self.state().get('embedded_in_volumes')))

    def _netgen_warning(self) -> None:
        if self.NETGEN_EMBEDDED_NOTE not in self.warnings:
            self.warnings.append(self.NETGEN_EMBEDDED_NOTE)

    def _hold_netgen_off(self):
        """DP-6545 (DP-5881 for the session). ``Mesh.OptimizeNetgen`` off
        for one volume pass of a model with an embedded sheet.

        MEASURED for DP-5881 (Plan 49 SR5, Gmsh 4.15.2, WSL): the Netgen
        optimiser segfaults on a volume with an embedded sheet, and in the
        session that kills the resident process. The page and the Options
        list may both have set the flag, so it is turned off here, just for
        the call, and the value they set is given back afterwards (their
        caches then stay true). Returns what was held, or ``None``.
        """
        from . import execution

        self._ledger_netgen = []
        if self._session is None or not self.embeds_role_sheets():
            return None
        try:
            held = float(self._session.call(
                'option.getNumber', 'Mesh.OptimizeNetgen'))
        except Exception:                                # noqa: BLE001
            return None
        if not held:
            return None
        self._session.call('option.setNumber', 'Mesh.OptimizeNetgen', 0.0)
        self._ledger_netgen.append(execution.ledger_entry(
            'gmsh/optimization/netgen', 1, 0, applied=False,
            note=self.NETGEN_EMBEDDED_NOTE))
        self._netgen_warning()
        return held

    def _give_netgen_back(self, held) -> None:
        if held is None or self._session is None:
            return
        try:
            self._session.call('option.setNumber', 'Mesh.OptimizeNetgen',
                               held)
        except Exception:                                # noqa: BLE001
            pass                # a session that died is rebuilt with its ops

    def _explicit_netgen_passes(self, timeout) -> int:
        """The explicit Netgen passes the batch run makes after the 3D pass.

        Plan 48 FIX3 (DP-4008). The batch runner calls
        ``mesh.optimize('Netgen')`` ``quality.netgenPasses`` times after the
        volume pass, when Optimize is on. MEASURED on the elbow: without them
        the step-by-step session held 2,068 tetrahedra where the batch run held
        2,047. They are made here as ``Optimize`` stages, so the timeline shows
        each one, and from the same page value the batch run reads.
        """
        quality = self.page_intent().get('quality') or {}
        passes = int(quality.get('netgenPasses', 0) or 0)
        if passes < 1 or not bool(quality.get('optimize', True)):
            return 0
        if self.embeds_role_sheets():
            # DP-6545 (Plan 49 SR5): the same segfault as
            # ``Mesh.OptimizeNetgen``; the batch run skips them too.
            from . import execution
            self._ledger_netgen.append(execution.ledger_entry(
                'gmsh/optimization/netgenPasses', passes, 0, applied=False,
                note=self.NETGEN_EMBEDDED_NOTE))
            self._netgen_warning()
            return 0
        done = 0
        for index in range(passes):
            stage = actions.run(
                self._session, 'optimize', {'method': 'Netgen'},
                timeline=self.timeline, measure=index == passes - 1,
                timeout=timeout)
            if not stage.ok:
                self.warnings.append(
                    f'Netgen pass {index + 1} of {passes}: {stage.error}')
                break
            done += 1
        return done

    def _mend_poor_cells(self, stage) -> None:
        """DP-9210. A few flat cells must not make the whole mesh Poor: as a
        run does, the step repairs them and says what it did. A mesh that is
        not Poor is left alone."""
        if not self._stage_on:
            return
        done = self._session.call('session.mend_poor_cells')
        if not done:
            return
        was_said = actions.inverted_notes(stage.after)
        quality = self._session.call('session.measure')
        stage.after = dict(actions._summary(self._session.state()),
                           quality=quality)
        stage.notes = (*(note for note in stage.notes
                         if note not in was_said), done['note'],
                       *actions.inverted_notes(stage.after))

    def _centre_split_option(self, value) -> None:
        try:
            self._session.call('option.setNumber',
                               'Mesh.SubdivisionAlgorithm', float(value))
        except Exception:                                # noqa: BLE001
            pass                # a session that died is rebuilt with its ops

    def _hold_centre_split(self) -> bool:
        """DP-9105. The barycentric split is made after the explicit Netgen
        passes, which make the cells anew and so undid it, here as in a run
        (``runner_v1.generate``). True when it was held back."""
        quality = self.page_intent().get('quality') or {}
        if (self._session is None
                or int(quality.get('netgenPasses', 0) or 0) < 1
                or not bool(quality.get('optimize', True))
                or self.embeds_role_sheets()):
            return False
        try:
            if float(self._session.call(
                    'option.getNumber',
                    'Mesh.SubdivisionAlgorithm')) != BARYCENTRIC:
                return False
        except Exception:                                # noqa: BLE001
            return False
        self._centre_split_option(0)
        return True

    def _split_about_centres(self, timeout) -> None:
        """DP-9105. What :meth:`_hold_centre_split` held back."""
        order = int((self.page_intent().get('export') or {}).get(
            'elementOrder', 1) or 1)
        self._centre_split_option(BARYCENTRIC)
        if order > 1:
            self._session.call('model.mesh.setOrder', 1)
        split = actions.run(
            self._session, 'subdivide',
            {'Mesh.SubdivisionAlgorithm': BARYCENTRIC},
            timeline=self.timeline, measure=True, timeout=timeout)
        if split.ok and order > 1:
            split = actions.run(
                self._session, 'set_order', {'order': order},
                timeline=self.timeline, measure=True, timeout=timeout)
        if not split.ok:
            raise RuntimeError(split.error)

    def _after_netgen_passes(self, stage, before: int) -> None:
        """DP-7223. The volume stage reports the mesh its Netgen passes left.

        MEASURED live (1.1.16 ef9168ec, lane HC, ERE-2, duct 0.04 m, layers
        off, Optimize on): the All row read 2,246 elements (2,243 on a second
        run) while the Mesh statistics line, drawn from the mesh after the
        explicit Netgen passes, read 2,244; Partition and Unpartition, which
        have no passes after them, agreed with the line. The passes ran
        after All's counts were taken and are not rows of their own, so the
        All row described a mesh that no longer existed. Its counts are now
        those of the last pass.
        """
        stages = getattr(self.timeline, 'stages', None) or []
        passes = [item for item in stages[before:]
                  if item is not stage and item.ok and item.after]
        if passes:
            before_them = actions.inverted_notes(stage.after)
            stage.after = dict(passes[-1].after)
            stage.notes = (*(note for note in stage.notes
                             if note not in before_them),
                           *actions.inverted_notes(stage.after))  # DP-8350

    def _notify(self, stage) -> None:
        if self._on_stage is not None:
            self._on_stage(stage)

    def cancel(self) -> None:
        if self._session is not None:
            self._session.cancel()

    def recover(self) -> None:
        """After a cancel or a crash: a fresh process plus the logged ops."""
        if self._session is None or self._session.alive and self._lost():
            return                     # DP-8042: it would stop there again
        try:
            self._session.rebuild()
        except Exception as error:                       # noqa: BLE001
            if not self._lost():
                raise
            words = self._lost_words()
            if self._given_up():
                # A new session has nothing of what the pages had set.
                self._model_restarted()
                self._model_blank = None
            raise RuntimeError(words) from error

    def stop_recovering(self) -> None:
        """DP-8452. End :meth:`recover`: the model is made anew when it is
        next needed."""
        stop = getattr(self._session, 'stop_rebuild', self.cancel)
        stop()

    def state(self) -> dict:
        if self._session is None or not self._session.alive:
            return {'nodes': 0, 'elements': {}, 'dims_meshed': []}
        return self._session.state()

    def handover(self, directory, **kwargs) -> dict:
        """The mesh, with quality arrays, for the viewport (``mesh.vtu``)."""
        kwargs.setdefault('surfaces', True)
        kwargs.setdefault('geometry', False)
        with self._lock:
            if self._session is None or not self._session.alive:
                raise actions.ActionRefusal(
                    'there is no mesh yet; generate one first')
            written = self._session.handover(directory, quality=True,
                                             **kwargs)
            if (Path(directory) == self.handover_path().parent
                    and (written.get('mesh') or {}).get('host_path')):
                self._handed = {
                    'entities': [tuple(pair) for pair in self._session.call(
                        'model.getEntities') or ()],
                    'passes': self._passes()}
            return written

    #: DP-8548. What :meth:`has_reference_surface` found last, and in which
    #: session.
    _reference_known: tuple = (None, True)

    def has_reference_surface(self) -> bool:
        """DP-8548. Whether :meth:`reference_surface` has CAD to give.

        Asked, not made, and never waited for: the window asks after every
        change of its scene. While the session works, what it said last.
        """
        session = self._session
        if session is None or not session.alive:
            return False
        if self._lock.acquire(blocking=False):
            try:
                found = session.call_if_free('model.occ.getEntities', 2)
            finally:
                self._lock.release()
            if found is not None:
                self._reference_known = session, bool(found)
        known, answer = self._reference_known
        return answer if known is session else True

    def reference_surface(self, directory, **kwargs) -> dict:
        """Plan 42 SG2 (D13). The open model's own surface, for the deviation
        tool when no geometry was imported in the shared step."""
        with self._lock:
            if self._session is None or not self._session.alive:
                raise actions.ActionRefusal(
                    'there is no Gmsh model open to measure against')
            return self._session.reference_surface(directory, **kwargs)

    def handover_path(self) -> Path:
        """Where the viewport's hand-over of this project's mesh is written."""
        return self.case_path / 'foammesh' / 'gmsh' / 'handover' / 'mesh.vtu'

    def analyse(self, dim: int = 3, hiding: float | None = None) -> dict:
        """Gmsh's AnalyseMeshQuality plugin on the session mesh (GN14)."""
        with self._lock:
            self.load_accepted_mesh_if_empty()          # DP-7169
            if self._session is None or not self._session.alive:
                raise actions.ActionRefusal(
                    'there is no mesh yet; generate one first')
            return self._session.analyse(dim=dim, hiding=hiding)

    # -- Gmsh plugins (GN20) -------------------------------------------------- #

    def plugin_directory(self) -> Path:
        """Where the ``.vtu`` of plugin views are written for the viewport."""
        return self.case_path / 'foammesh' / 'gmsh' / 'plugins'

    def run_plugin(self, name: str, numbers: dict | None = None, *,
                   view: int | None = None,
                   other_view: int | None = None,
                   time_limit: float | None = None) -> dict:
        """Run Gmsh plugin *name* on the session; refuse what it cannot do.

        Plan 48 TL: under the plugin time limit (*time_limit* seconds for
        this call, 0 for none); a plugin that does not return (CurvedBndDist
        on Gmsh 4.15.2) is refused with the limit named and the session is
        restarted.
        """
        from . import plugin_catalogue as catalogue

        try:
            entry = catalogue.plugin(name)
        except KeyError as error:
            raise actions.ActionRefusal(str(error.args[0])) from None
        if entry.unavailable:
            raise actions.ActionRefusal(entry.unavailable)
        try:
            # Plan 48 GM9 (DP-4301). Every option goes, the string ones too:
            # plugin options are sticky inside a Gmsh process.
            merged = catalogue.full_values(name, numbers)
            numbers, strings = catalogue.split_values(name, merged)
        except ValueError as error:
            raise actions.ActionRefusal(str(error)) from None
        if entry.needs_view and view is None:
            raise actions.ActionRefusal(
                f'{entry.title} works on a view: run a plugin that makes one '
                '(Distance, Analyse mesh quality, Skin of a view) and choose '
                'it as the input view.')
        with self._lock:
            self.load_accepted_mesh_if_empty()
            if self._session is None or not self._session.alive:
                raise actions.ActionRefusal(
                    'there is no mesh yet; generate one first')
            if not (self._session.state() or {}).get('nodes'):
                raise actions.ActionRefusal(
                    'there is no mesh yet; generate one first')
            seconds = self._limit('plugin', time_limit)
            try:
                return self._session.plugin_run(
                    name, self.plugin_directory(), numbers,
                    edits=catalogue.edits_mesh(name, merged), view=view,
                    other_view=other_view, strings=strings,
                    timeout=seconds or None)
            except Exception as error:                  # noqa: BLE001
                self._raise_limit(error, f'the {name} plugin', seconds)
                raise

    def load_accepted_mesh_if_empty(self) -> bool:
        """DP-7169. Open the accepted run's mesh when the session holds none.

        The guided Generate & Proceed meshes through the facade, so the
        resident session held no mesh, and Gmsh tools > Plugins answered
        "there is no mesh yet; generate one first" under a mesh the viewport
        showed and the Run table counted (manual round, lane G3, duct.step,
        3,568 cells). The tools that work on the session's mesh now read the
        accepted run's ``mesh.msh`` first, as the Export page does (SG15A).
        Answers whether a mesh was loaded; with no accepted run, nothing.

        DP-8981. Also when the run is newer than the mesh the session holds:
        after a step by step and then a Generate, the tools worked on the mesh
        of the step by step under the run's on screen. Not where a file a
        person opened or a script made the model, which would be lost.
        """
        from . import run_mesh
        with self._lock:
            live = self._session
            held = bool(live is not None and live.alive and (
                live.state() or {}).get('nodes'))
            if held and (self._opened or self.builder()._scripts_run()):
                return False
            try:
                run = run_mesh.accepted_mesh(
                    getattr(self, 'case_path', None), changed_too=True)
            except run_mesh.RunMeshRefused:
                return False
            if held and not run_mesh.newer(self, run):
                return False
            try:
                run_mesh.load(self, run)
            except run_mesh.RunMeshRefused:
                return False
            return True

    def plugin_views(self) -> list:
        with self._lock:
            if self._session is None or not self._session.alive:
                return []
            return self._session.plugin_views()

    def remove_plugin_view(self, tag: int | None = None) -> dict:
        with self._lock:
            if self._session is None or not self._session.alive:
                return {'removed': [], 'left': []}
            return self._session.plugin_remove(tag)

    def statistics(self) -> dict:
        """Gmsh's Statistics window for the mesh last handed to the viewport.

        Read from the hand-over's own arrays, so it describes exactly the
        cells that are drawn, and carries the timings of the passes that made
        them (DP-7829: not those of an earlier model of the session).
        """
        from . import element_quality

        arrays = element_quality.read_handover_arrays(self.handover_path())
        return element_quality.statistics(
            arrays, self._handed['passes'] if self._handed
            else self._passes())

    # -- entities, picking, physical groups (GN4) ------------------------ #

    def entity_model(self, directory, *, meshed: bool = False) -> tuple:
        """Import once, then ``(entity rows, geometry.vtp host path)``.

        DP-5710. The model a person picks from is the one a build and the
        batch run work on: the import with the early controls, without the
        late stages (boundary layers, periodic pairs, groups, recombination,
        automatic structuring). Reading it never applies them; while they are
        on the model (after a generate) the rows and geometry kept just
        before they were applied are given. *meshed* asks for the model the
        mesh is made on instead (the visibility table of the mesh display).
        """
        import shutil

        from . import session_entities as entities

        with self._lock:
            cut = self._pick_cut and self._domain_wanted() \
                and not self._opened
            self.ensure_geometry(late=False, domain=cut)
            snapshot = (self._pick_snapshot
                        if self._stage_done & set(self.LATE_STAGES) else None)
            if self.DOMAIN_STAGE in self._stage_done and not cut:
                snapshot = self._bodies_snapshot     # DP-8364
            if not meshed and snapshot is not None:
                vtp = snapshot.get('vtp')
                if vtp:
                    target = Path(directory)
                    target.mkdir(parents=True, exist_ok=True)
                    vtp = str(shutil.copyfile(vtp, target / Path(vtp).name))
                return list(snapshot['rows']), vtp
            written = self._session.handover(directory, mesh=False,
                                             geometry=True)
            rows = entities.entity_rows(self._session)
            self._emptied = False                   # it is seen: DP-8752
        return rows, (written.get('geometry') or {}).get('host_path')

    def shows_build_alone(self) -> bool:
        """DP-8595. Whether a model of Build solid stands beside an import
        that is not prepared, and can be shown without it."""
        from .execution import build_stands_alone

        return (self.import_waits() and build_stands_alone(self.case_path)
                and self._only_built())

    def build_alone(self, directory) -> tuple:
        """DP-8595. ``(entity rows, geometry.vtp host path)`` of what Build
        solid made, to be looked at while the import beside it waits. The
        steps are made on an empty model; the import comes in as ever once it
        is prepared."""
        from . import session_entities as entities

        with self._lock:
            self.ensure_session()
            self._begin_again()
            # what is there may stand on an import, or have layers on it
            self._forget_stages()
            self._model_blank = None
            self._bring_build_back()
            written = self._session.handover(directory, mesh=False,
                                             geometry=True)
            rows = entities.entity_rows(self._session)
        return rows, (written.get('geometry') or {}).get('host_path')

    # -- geometry build (GN3) ---------------------------------------------- #

    def builder(self):
        """The project's :class:`geometry_build.GeometryBuilder`."""
        from . import geometry_build

        with self._lock:
            if self._builder is None:
                self._builder = geometry_build.GeometryBuilder(
                    self._shape_session)
                self._builder.on_restart = self._model_restarted
                self._builder.on_remade = self._shapes_remade
                self._builder.as_a_run = self.as_a_run
                self._builder.on_shaped = lambda: self._own_groups().follow(
                    self._session)
                self._builder.case_path = self.case_path
                self._builder.take_stored_steps()
            return self._builder

    def build_steps(self) -> list:
        """DP-9569. The steps of the build, without waiting for the session:
        it may be starting, or meshing, on another thread."""
        from . import geometry_build

        builder = self._builder
        return (geometry_build.load_steps(self.case_path)
                if builder is None else list(builder.steps))

    def build_moved(self) -> None:
        """DP-9505. The build of the project got a step, or lost one, without
        Gmsh: the next look at the model makes it again."""
        self._model_blank = None
        self._pick_snapshot = self._bodies_snapshot = None
        if self._builder is not None:
            self._builder.take_stored_steps()
            self._builder.keep_steps()
            self._builder._model_changed()               # noqa: SLF001

    def _model_restarted(self) -> None:
        """A kernel change emptied the model (DP-5730).

        The import and the stages played on it went with it, so they are
        forgotten: the steps built again next go through
        :meth:`_build_session`, which imports the prepared geometry first,
        as the batch run imports before it plays the build.
        """
        with self._lock:
            self._imported, self._model_blank = (), True
            self._forget_stages()
            self._loadedRunMeshKey = None
            self._fields_key = None
            self._sizes_key = None
            self._automatic_key = None
            self._growth_key = None
            self._point_sizes_key = None
            self._entities_key = None
            self._page_key = None
            self._overrides_key = None

    def _shapes_remade(self) -> None:
        """DP-8178. A command was taken out of a model whose stages could not
        be played without it: the session holds the shapes alone."""
        with self._lock:
            again = bool(self._geometry_paths()) or self._only_built()
            self._model_restarted()
            if self._opened or not again:
                self._model_blank = False      # nothing else can bring it back
                self._own_groups().make_again(self._session)
            else:
                self._model_blank = None       # made again with what is on it

    def _build_session(self, domain: bool = True):
        """The session, with the prepared geometry in it when there is one.

        DP-5710. The batch run replays the build steps right after the import
        (the ``geometry`` hook), before the boundary layers and the other late
        stages, so the build is made on that model here too: the late stages
        are not applied, and any already applied are taken back off. The next
        generate applies them again, after the build, in the batch order.
        *domain*: with the outer domain round the model (DP-8364), for what is
        set on the model that is meshed.
        """
        paths = tuple(self._geometry_paths())
        if paths or (domain and self._built() and self._domain_wanted()):
            self.ensure_geometry(late=False, domain=domain)
            self._rewind_late_stages()
        else:
            self.ensure_session()
            self._bring_build_back()
            self._rewind_late_stages()
        return self._session

    def script_session(self):
        """The session a script is run in: with the built model in it, for
        the next look at a model built only here starts from the build, and
        what a script made on an empty one would go (DP-8049)."""
        with self._lock:
            session = self.ensure_session()
            if not self._geometry_paths():
                self._bring_build_back()
            return session

    def _bring_build_back(self) -> None:
        """DP-8049. A model made only here is built again in a new process.

        Nothing is imported in such a project, so nothing brought the solids
        built before back: the model held those built since the process
        started, though a run meshes them all. Done once for each process,
        before anything is built in it.

        DP-8658. And again where the session holds something else, as the mesh
        of a run read back: the case has no import when this is asked.
        """
        if (self._model_blank is None or self._imported) and self._built():
            session = self._session
            session.call('clear')
            session.call('model.add', 'foammesh')
            self._model_restarted()
            self._model_blank = None        # until it is whole
            self._replay_build()
            self._own_groups().make_again(session)
            self._emptied = False
        self._model_blank = False

    def _domain_wanted(self) -> bool:
        return bool((self.page_intent().get('farfield') or {}).get('enabled'))

    def _rewind_late_stages(self, first=()) -> None:
        applied = [name for name in (*first, *self.LATE_STAGES)
                   if name in self._stage_done]
        if not applied or not self._stage_on or self._session is None:
            return
        try:
            with self.as_a_run('Take the late stages back'):
                report = self._session.call('session.stage_unapply', applied)
        except actions.ActionRefusal:
            raise                                        # it was cancelled
        except Exception as error:                       # noqa: BLE001
            text = str(error)
            if ': ' in text and text.split(': ', 1)[0].isidentifier():
                text = text.split(': ', 1)[1]
            raise actions.ActionRefusal(
                'the geometry is built on the imported model, before the '
                'boundary layers and the other late stages, as the batch run '
                'builds it; those stages could not be taken back off the '
                'model: ' + text) from error
        self._stage_done.difference_update(applied)
        self._pick_snapshot = None
        if self.DOMAIN_STAGE in applied:
            self._bodies_snapshot = None
        self._loadedRunMeshKey = None
        self._take_stage_report(report)

    def build(self, op_id: str, values: dict):
        with self._lock:
            return self.builder().run(op_id, values)

    def parameters(self):
        return self.builder().parameters

    # -- DP-8589: what a picture of the model has to follow ---------------- #

    _model_left = ''
    #: DP-8752. The model was emptied, and what the case has is not in it yet.
    _emptied = False
    _BACK = ('The model was empty, so the geometry of the case was put back '
             'into it first.')

    def take_model_left(self) -> str:
        """What was done to the model since this was last asked: ``''``
        nothing, ``'changed'`` what is on it or how it is meshed,
        ``'shaped'`` its shapes, ``'empty'`` nothing is left of it."""
        left, self._model_left = self._model_left, ''
        return left

    def _leaves(self, entities, shaped: bool = True) -> None:
        """Note that the model is another one now, of *entities* (counts by
        dimension, when they are known)."""
        if isinstance(entities, dict):
            entities = list(entities.values())
        self._emptied = entities is not None and not any(entities)
        if self._emptied:
            self._model_left = 'empty'
        elif shaped or not self._model_left:
            self._model_left = 'shaped' if shaped else 'changed'

    @contextlib.contextmanager
    def _noting_a_failure(self):
        """What fails half way has changed the model as well."""
        try:
            yield
        except GmshSessionError as error:
            if error.left is not None:
                self._leaves(error.left)
            if any(error.left or ()) and error.op in self._MAKES_BODIES:
                # DP-8800. What it left there is said with the failure.
                note = self._with_note({}).get('note')
                if note:
                    error.args = (f"{str(error).rstrip('. ')}. {note}",)
            raise

    #: What puts something on the model that a run does not mesh.
    _MAKES_BODIES = ('session.script', 'session.geo_lines', 'session.open',
                     'session.read_file')

    # -- open, merge, reclassify (GN5) ------------------------------------- #

    def open_model(self, path, mode: str = 'open', **options) -> dict:
        """File > Open / Merge.  Returns the session's account of the read.

        Open replaces the model (and the prepared geometry stops being
        imported); Merge adds to what is there, importing the prepared
        geometry first when nothing else was opened.

        DP-7373. A run may have written its own mesh in another unit. The
        session's model is in metres, so that mesh is brought to metres as it
        is read; a write then scales it once, to the unit chosen now. The same
        for a file saved in another unit (DP-7401), and for one merged into
        the model (DP-7404).

        DP-8430. A file that changes the model is refused while a mesh was
        made from it, as a script is; a visibility file only hides and shows.
        """
        from . import import_formats as formats

        request = formats.plan_open(path, mode, **options)
        if request.kind == 'geo':
            self._refuse_script()
        elif request.kind != 'visibility' or request.mode == 'open':
            # Open empties the model before it reads even a .vis file.
            self._refuse_change(f'{request.mode} file')
        with self._lock:
            emptied = self._emptied
            with self._noting_a_failure():
                result = self._read_file(path, request)
            if emptied and not self._emptied:
                self._leaves(None)                              # DP-8752
            if request.kind == 'visibility' and request.mode != 'open':
                _tell_opened(path)
                return result
            read = result or {}
            there = read.get('reclassified') or read
            self._leaves(
                there.get('after') or there.get('entities'),
                # a merged result, or a mesh on the shapes there, adds none
                request.mode == 'open' or any(
                    (read.get('added') or {0: 1}).values()))
            answer = self._with_note(result, request.mode == 'open')
        _tell_opened(path)
        return answer

    def _with_note(self, answer, replaced: bool = False):
        """DP-8659. *answer* with what a run will not mesh of the model."""
        from .left_out import said_of_the_model

        note = said_of_the_model(getattr(self, 'case_path', None), replaced)
        return dict(answer, note=note) if note and isinstance(
            answer, dict) else answer

    def _read_file(self, path, request) -> dict:
        from .manifest import metres_per_file_unit

        with self._lock:
            if request.mode == 'merge' and not self._opened:
                self._build_session()
            else:
                self.ensure_session()
                if request.mode == 'merge':
                    self._begin_again()                      # DP-8042
            session = self._session
            self._apply_importer_rows_for_open(request.path)
            # Plan 48 DP-4050 / DP-4051: a reader the Open list lacks, or a
            # gzip file, is read by ``session.read_file``.
            kwargs = request.kwargs()
            metres = metres_per_file_unit(path)
            if metres != 1.0:
                kwargs['metres_per_unit'] = metres
            classify = None
            if request.reader:
                classify = kwargs.pop('classify', None)
                kwargs = {'mode': request.mode}
            try:
                result = self._read_model(lambda: session.call(
                    request.operation, session.runtime_path(request.path),
                    **kwargs), request.mode)
                if classify is not None:
                    result['reclassified'] = session.call(
                        'session.reclassify', **classify)
            except GmshSessionError as error:
                if request.mode == 'merge' and any(error.left or ()):
                    self._joined(request)                       # DP-8800
                raise
            self._joined(request)
            if request.mode == 'open':
                self._opened, self._opened_over = [request.path], None
                self._structured = None
                self._forget_own_groups()
                self._forget_stages()                       # DP-8132
            self.apply_page_controls()
            self.apply_overrides_if_changed()
            return result

    def _joined(self, request) -> None:
        """A file was read: the model is not the one of the case alone."""
        self._loadedRunMeshKey = None
        self._surface_faults = {}
        self._session.lost = ''
        self._model_blank = False
        if request.mode != 'open' and request.kind != 'visibility':
            self._opened.append(request.path)
        self._fields_key = None
        self._sizes_key = None
        self._automatic_key = None
        self._growth_key = None
        self._point_sizes_key = None
        self._entities_key = None
        self._page_key = None
        self._overrides_key = None

    def _read_model(self, read, mode: str = 'open'):
        """*read* a file in place of the model.

        DP-8042. A file that cannot be read leaves an empty model where it
        was to come: nothing is imported or opened any more, so the next run
        starts from the geometry of the case.
        """
        try:
            return read()
        except Exception as error:
            session = self._session
            if mode == 'open' and session.alive and (
                    getattr(error, 'left', None) is not None or not any(
                        ((session.state() or {}).get('entities') or {0: 1}
                         ).values())):
                if getattr(error, 'left', None) is not None:
                    error.left = [0, 0, 0, 0]        # half a file is no model
                session.call('session.clear_model')
                session.lost = ''
                self._opened = []
                self._model_restarted()
                self._model_blank = None
            raise

    def open_script(self, path, values: dict | None = None) -> dict:
        """Open the ``.geo`` *path* in place of the model (Script of the
        model), with the ONELAB *values* when there are any.

        DP-8042. The panel told the session alone, so a later run took the
        script for the geometry of the case. The script is what a run meshes
        until the geometry is prepared anew.
        """
        self._refuse_script()
        with self._lock:
            session = self.ensure_session()
            runtime = session.runtime_path(path)
            with self._noting_a_failure():
                result = self._read_model(lambda: session.call(
                    'session.onelab_run', runtime, values) if values
                    else session.call('session.open', runtime))
            self._leaves(result.get('entities'))
            if not values:
                result['parameters'] = session.call(
                    'session.onelab_parameters')['parameters']
            session.lost = ''
            self._structured = None
            self._forget_own_groups()
            self._model_restarted()
            self._model_blank = False
            self._opened = [str(path)]
            self._opened_over = tuple(
                str(Path(p)) for p in self._geometry_paths())
            answer = self._with_note(result, True)
        from .script_export import model_geo_path

        case = getattr(self, 'case_path', None)
        # Reload model reads FoamMesh's own copy of the edited script.
        if case is None or Path(path) != model_geo_path(case):
            _tell_opened(path)
        return answer

    def _refuse_script(self) -> None:
        """DP-8329. A script that changes the model is refused while a mesh
        was made from it, as Remove last command and every other edit are."""
        self._refuse_change('run script')

    def _refuse_change(self, what: str) -> None:
        """DP-8430. Refuse a change to the model a mesh was made from."""
        from .geometry_build import refuse_while_meshed

        refuse_while_meshed(getattr(self, 'case_path', None),
                            f'geometry ({what})')

    def refuse_to_lose_the_model(self, what: str) -> None:
        """DP-8430. The same for *what* empties the model, or takes it back
        to an earlier one, where a file a person opened or a script made it.
        The geometry of the case and the built solids are made again."""
        if self._opened or self.builder()._scripts_run():
            self._refuse_change(what)

    def run_script(self, operation: str, text: str) -> dict:
        """Run the *text* of the "Run script" box on the model.

        DP-8537. The answer counts the model the pickers show. With boundary
        layers grown on it, a body of one volume was "7 volumes". The mesh
        of a run read back has parts and no model, so nothing is counted.
        """
        answer = self._run_script(operation, text)
        if not isinstance(answer, dict) or 'entities' not in answer:
            return answer
        rows = self._rows_picked_from()
        if not answer.get('changed') and not self._holds_the_geometry():
            answer = {key: value for key, value in answer.items()
                      if key != 'entities'}
        elif rows:
            answer = dict(answer, entities=[
                sum(int(row['dim']) == dim for row in rows)
                for dim in range(4)])
        return answer

    def _run_script(self, operation: str, text: str) -> dict:
        """Run it, and see whether it left a model.

        DP-8684. A script that empties the model is a Clear: what the case
        has is made again for the next look, build step or mesh.
        """
        with self._lock:
            emptied = self._emptied
            try:
                with self._noting_a_failure():
                    answer = self._script_answer(operation, text)
            except GmshSessionError as error:
                if emptied and not self._emptied:
                    self._leaves(None)                          # DP-8752
                self._cleared_by_a_script(error.left)
                raise
            back = emptied and not self._emptied
            if back:
                self._leaves(None)
            if isinstance(answer, dict) and answer.get('changed'):
                self._cleared_by_a_script(answer.get('entities'))
                self._leaves(answer.get('entities'),
                             bool(answer.get('shaped', True)))
            if isinstance(answer, dict) and answer.get('shaped'):
                answer = self._with_note(answer)
            if back and not self._emptied and isinstance(answer, dict):
                answer = dict(answer, note=' '.join(filter(
                    None, (self._BACK, answer.get('note')))))
            return answer

    def _cleared_by_a_script(self, entities) -> None:
        if entities is not None and not any(entities):
            self.clear_model()
            self._model_left = 'empty'

    def _script_answer(self, operation: str, text: str) -> dict:
        """Run it in the session.

        DP-8329. The script went to the session past the lock of the step.
        One that only reads runs on a locked step too. And a session that
        holds no more than the mesh of the last run gets the geometry before
        the script changes it: that came at the next look at the model, and
        what the script had made was gone.
        """
        from .geometry_build import is_meshed

        with self._lock:
            session = self._session
            if session is None or not session.alive:
                session = self.script_session()
            meshed = is_meshed(getattr(self, 'case_path', None))
            if meshed or not self._holds_the_geometry():
                try:
                    return session.call(operation, text, reads_only=True)
                except GmshSessionError as error:
                    if 'the script changes the model' not in str(error):
                        raise
                if meshed:
                    self._refuse_script()
                if self._imported and not self._geometry_paths():
                    self._model_blank = None    # the built solids, not a mesh
                try:
                    self.ensure_geometry(late=False)
                except actions.ActionRefusal:
                    pass                    # nothing prepared: on what is there
                session = self._session
            if self._stage_done & set(self.LATE_STAGES):
                # As before a build step, the layers come off. Their volumes
                # are in the built-in kernel, OpenCASCADE holds nothing then,
                # and a box of the script took their numbers: "Could not fix
                # wire in surface 13", and the next mesh ended the process.
                try:
                    return session.call(operation, text, keep_shapes=True)
                except GmshSessionError as error:
                    if 'the script changes the model' not in str(error):
                        raise
                self._rewind_late_stages()
                session = self._session
            return session.call(operation, text)

    def _holds_the_geometry(self) -> bool:
        if self._opened:
            return True
        paths = tuple(str(Path(p)) for p in self._geometry_paths())
        return self._imported == paths and (
            bool(paths) or self._model_blank is not None or not self._built())

    def _apply_importer_rows_for_open(self, path) -> None:
        """Plan 48 GM3. File > Open reads through the same importer options.

        The unit and the scale are the dialog's own (``open_file`` sets them
        around the read), so those two rows are left out.
        """
        rows = [row for row in self.importer_rows([str(path)])
                if row.control not in ('geometry.unit',
                                       'gmsh/healing/importScaling')]
        for row in rows:
            self._set_row(row, self._ledger_import)

    def open_run_mesh(self, path) -> dict:
        """Plan 42 SG15A. Open an accepted run's mesh for the Export page.

        The mesh replaces the model, but it is not a file the user chose to
        work on: the prepared geometry stays the thing Generate meshes, so the
        next Generate clears this mesh and imports the geometry again (the
        marker in ``_imported`` is a path the prepared geometry never has).
        """
        from . import import_formats as formats

        with self._lock:
            own = dict(self._own_groups().held)
            # DP-8430: also on a locked step, for this is its own mesh
            result = self._read_file(path, formats.plan_open(path, 'open'))
            self._own_groups().take(own)        # they are of the geometry
            self._opened = []
            self._imported = (str(path),)
        return result

    def _raise_limit(self, error, what: str, seconds) -> None:
        """Turn a call that passed its time limit into the refusal, with the
        session restarted from its log (Plan 48 TL)."""
        if seconds and actions.is_time_limit(error):
            raise actions.TimeLimitRefusal(
                what, seconds,
                actions.restart_after_limit(self._session)) from None

    def reclassify(self, *, time_limit: float | None = None,
                   **options) -> dict:
        """Mesh > Reclassify 2D with every classifySurfaces argument."""
        from . import import_formats as formats

        args = formats.reclassify_arguments(**options)
        self._refuse_change('reclassify')
        with self._lock, self._noting_a_failure():
            self.ensure_geometry()
            answer = actions.call_with_limit(
                self._session, actions.LIMIT_WHAT['reclassify'],
                self._limit('reclassify', time_limit),
                'session.reclassify', **args)
            self._leaves((answer or {}).get('after'))
            return answer

    def create_topology(self, make_simply_connected: bool = True,
                        export_discrete: bool = True, *,
                        time_limit: float | None = None) -> dict:
        self._refuse_change('create topology')
        with self._lock, self._noting_a_failure():
            self.ensure_geometry()
            answer = actions.call_with_limit(
                self._session, actions.LIMIT_WHAT['topology'],
                self._limit('topology', time_limit),
                'session.create_topology',
                make_simply_connected=bool(make_simply_connected),
                export_discrete=bool(export_discrete))
            self._leaves((answer or {}).get('after'))
            return answer

    def create_geometry(self, dim_tags=None) -> dict:
        self._refuse_change('create geometry')
        with self._lock, self._noting_a_failure():
            self.ensure_geometry()
            answer = self._session.call(
                'session.create_geometry',
                dim_tags=[list(t) for t in dim_tags or ()])
            self._leaves((answer or {}).get('after'))
            return answer

    def remesh_surfaces(self, angle: float = 40.0, curve_angle: float = 180.0,
                        size: float = 0.0) -> dict:
        """Close the surface mesh of the model into one meshable volume."""
        from . import import_formats as formats

        formats.reclassify_arguments(angle, curve_angle=curve_angle)
        self._refuse_change('close into a volume')
        with self._lock, self._noting_a_failure():
            self.ensure_geometry()
            if size:
                # DP-7857. A size given here is a mesh setting like the
                # page's: a mesh made before it is not what the next pass
                # starts from (a 3D kept the old surface at its old size).
                self._meshed_with = None
            answer = self._session.call(
                'session.remesh_surfaces', angle=float(angle),
                curve_angle=float(curve_angle), size=float(size))
            self._leaves((answer or {}).get('after'))
            return answer

    def physical_editor(self):
        from . import session_entities as entities

        with self._lock:
            # DP-5710: reading or editing the groups never applies the late
            # stages (they are applied by a generate)
            self.ensure_geometry(late=False)
            return entities.PhysicalGroupEditor(
                self._session, self._refuse_built_group, self._own_groups(),
                self._follow_groups, self._entities_now)

    def _entities_now(self, dim, tags) -> list:
        if self._layers_on_model():
            return self._session.call('session.entities_now', dim, list(tags))
        return list(tags)

    _stage_done, stage_statistics = frozenset(), {}

    def _layers_on_model(self) -> bool:
        return bool('layers' in self._stage_done
                    and self.stage_statistics.get('layers'))

    def _rows_picked_from(self):
        """The entities the pickers show, where the model holds others."""
        return (self._pick_snapshot or {}).get('rows') \
            if self._layers_on_model() else None

    def _follow_groups(self, groups) -> None:
        """DP-8064. A run gives its patches the names of the groups as they
        are now: before, only a model with declared patch roles did, so a
        boundary a person named on any other one was in no mesh."""
        self.builder().follow_names(
            [(g.dim, g.tag, g.name, g.entities) for g in groups])

    #: What a person made in the physical-group table (DP-8010).
    _own = None

    def _own_groups(self):
        from . import session_entities as entities

        if self._own is None:
            self._own = entities.OwnGroups(
                getattr(self, 'case_path', None))
            self._own.picked = self._rows_picked_from
        return self._own

    def told_of_groups(self) -> str:
        """What to say of the groups a changed geometry took, once, and of
        those a run cannot put in its mesh (DP-8064)."""
        from .geometry_build import own_groups_note

        told = self._own.told() if self._own is not None else ''
        case = getattr(self, 'case_path', None)
        note = '' if self._opened or case is None else own_groups_note(case)
        return ' '.join(text for text in (told, note) if text)

    def _refuse_built_group(self, dim: int) -> None:
        """DP-7902. The patch roles, the built surfaces and the regions a
        run plays follow the surface and volume groups of a built model;
        every other group is the session's alone."""
        if dim in (2, 3):
            self.builder().refuse_if_meshed('physical groups',
                                            built_only=True)

    def seed_shared_groups(self) -> dict:
        """Plan 42 SG13 (D7). Seed the open model with the shared surface
        names as physical groups, and make linked groups follow a rename.

        Nothing is seeded once a file was opened or merged: the tag join is
        valid only while the session holds the staged files in job order.
        Returns ``{'groups': [...], 'report': [...], 'origins': {tag: uuid}}``.
        """
        from foammesh.core.geometry import PreparedGeometryStore
        from . import shared_names

        with self._lock:
            # DP-5731: seeding names the model a person picks from and
            # builds on, so the late stages are not played for it (a reseed
            # after each build played them, minutes on a swept volume)
            self.ensure_geometry(late=False)
            editor = self.physical_editor()
            editor._own = None      # the shared names are no person's groups
            if self._opened or self._built():
                # DP-5724: a geometry build renumbers the model, so a tag no
                # longer names the staged surface it named (the rectangle
                # that took tag 1 was put in the pipe's pipe_wall1 group)
                links = shared_names.load_links(self.case_path)
                return {'groups': editor.groups(), 'report': [],
                        'origins': {l['tag']: t for t, l in links.items()}}
            prepared = PreparedGeometryStore(self.case_path).current()
            surfaces = [int(t) for _d, t in self._session.call(
                'model.getEntities', 2) or ()]
            shared = shared_names.shared_surface_groups(
                prepared, surface_tags=surfaces,
                names=(getattr(self, '_names', None) or dict)()
                or shared_patch_names(self.case_path))
            links, report = shared_names.sync(
                editor, shared, shared_names.load_links(self.case_path))
            shared_names.save_links(self.case_path, links)
            return {'groups': editor.groups(), 'report': report,
                    'origins': {l['tag']: t for t, l in links.items()}}

    def _built(self) -> bool:
        """Whether the model holds a geometry build (DP-5724)."""
        from .execution import geometry_build_steps

        if self._builder is not None and self._builder.steps:
            return True
        return bool(geometry_build_steps(self.case_path))

    def coherence(self) -> dict:
        from . import session_entities as entities

        self._refuse_change('coherence')
        with self._lock:
            self.ensure_geometry(late=False)
            with self._noting_a_failure():
                return entities.coherence(self._session)

    def close(self) -> None:
        with self._lock:
            if self._session is not None:
                self._session.close()
            self._session = None
            self._imported = ()
            self._opened = []
            self._pick_snapshot = self._bodies_snapshot = None
            if self._pick_dir is not None:
                from foammesh.support import temp_folders
                temp_folders.remove(self._pick_dir)
                self._pick_dir = None


def shared_patch_names(case_path) -> dict:
    """``{patch_uuid: name}`` from the patch records the shared Rename edits,
    each name written once as a preparation writes it (DP-8028). For a model
    with no open project; one has the names of its Geometry page."""
    try:
        from foammesh.core.geometry import PreparedGeometryStore

        groups = PreparedGeometryStore._groups(          # noqa: SLF001
            PreparedGeometryStore(Path(case_path)).source.entries(), {})
    except Exception:                                # noqa: BLE001
        return {}
    return {group.patch_uuid: group.solver_name for group in groups}


def geometry_paths_from_prepared(case_path) -> tuple:
    """The staged sources of the project's current prepared geometry."""
    from foammesh.core.geometry import PreparedGeometryStore
    from .execution import only_the_seed, prepared_geometry_paths

    current = PreparedGeometryStore(Path(case_path)).current()
    if current is None:
        return ()
    # WALK-2. The reader wants the revision reference (its root and
    # manifest), as the facade's run hands it, not the store's result.
    reference = getattr(current, 'reference', None) or current
    paths = tuple(prepared_geometry_paths(reference, Path(case_path)))
    # DP-8044. The solid that stands for a model made with Build solid is no
    # part of it: here the model is what was built, as in the batch run.
    return () if only_the_seed(case_path, paths) else paths


# -- Plan 48 GM3: reaching the page controls from a project ----------------- #

def stored_overrides(text) -> dict:
    """DP-6546 (finishes DP-2956). The Options-panel text of the project
    over the start-up defaults (the start-up ``.opt`` file and the saved
    defaults), exactly as the batch run derives them
    (``plan_derivation.derive_option_overrides``): the project's own value
    wins, a default fills only an option the project does not mention.

    Raises :class:`option_catalogue.OptionRefusal` for a bad text or an
    unreadable start-up file, as ``overrides_from_text`` does.
    """
    return catalogue.with_startup_defaults(catalogue.overrides_from_text(text))


def _startup_key() -> tuple:
    """DP-6546. The start-up defaults as a cache key (they can be saved
    again while a project is open)."""
    try:
        return tuple(sorted((str(k), repr(v)) for k, v in
                            catalogue.startup_defaults().items()))
    except Exception as error:                           # noqa: BLE001
        return (('refused', str(error)),)


#: The session's reader of an option, by how it is stored.
_GETTERS = {'number': 'option.getNumber', 'string': 'option.getString',
            'color': 'option.getColor'}
#: The options the automatic size field holds at 0 (``sizefield_consumer_v1``).
HELD_BY_THE_FIELD = ('Mesh.MeshSizeExtendFromBoundary',
                     'Mesh.MeshSizeFromPoints', 'Mesh.MeshSizeFromCurvature')
#: DP-6545. The roles ``stages/roles.py`` embeds in a volume.
#: ``Mesh.SubdivisionAlgorithm`` of "Split every cell about its centre".
BARYCENTRIC = CELL_SHAPE['barycentric']
EMBEDDED_ROLES = ('internalFace', 'blockingBaffle')


def intent_embeds_role_sheets(intent) -> bool:
    """DP-6545. ``RolesStage.embeds_role_sheets`` of the batch run, asked of
    a job intent: a valid surface whose role is an internal face or a
    blocking baffle."""
    block = (intent or {}).get('surfaceIntent')         if isinstance(intent, dict) else None
    if not isinstance(block, dict):
        return False
    return any(isinstance(surface, dict)
               and surface.get('role') in EMBEDDED_ROLES
               and not surface.get('closesZone')
               and surface.get('state', 'valid') == 'valid'
               for surface in block.get('surfaces') or ())


def intent_embeds_in_a_volume(intent) -> bool:
    """DP-7814. Whether a job intent has an Embed row into a volume, which
    the Netgen optimiser crashes on as it does on an embedded sheet."""
    rows = intent.get('entityControls') if isinstance(intent, dict) else None
    return any(row.get('kind') == 'embed' and row.get('enabled', True)
               and dict(row.get('params') or ()).get('in_dim') == 3
               for row in rows or ())


#: DP-8351. What the batch run alone does after its passes: an error in it is
#: said by the run, and stops no pass here.
RUN_ONLY = ('meshActions',)


def page_intent_reader(case_session, *, profile=None) -> Callable[[], dict]:
    """A callable giving the job intent (as a dict) of an open project.

    It is ``execution.derive_page_intent`` over the project's own database
    and prepared geometry: the very derivation ``write_job`` runs for the
    batch job, so a page control means the same on either path.
    """
    def read() -> dict:
        from foammesh.core.geometry import PreparedGeometryStore
        from .execution import derive_page_intent

        case_path = Path(case_session.case_path)
        prepared = PreparedGeometryStore(case_path).current()
        reference = getattr(prepared, 'reference', None) or prepared
        bbox = None
        if prepared is not None:
            from foammesh.core.facade.domain_operations import _prepared_bbox
            bbox = _prepared_bbox(prepared)
        return derive_page_intent(
            case_session.state.db, bbox, case_path,
            prepared_geometry=reference, profile=profile,
            without=RUN_ONLY).to_dict()

    def job(only=None) -> dict:
        """Plan 48 RR (DP-4009). The job ``write_job`` would write for a
        batch run of this project, unwritten: what the shared stage
        functions read in the session."""
        from foammesh.core.geometry import PreparedGeometryStore
        from .execution import derive_page_intent, session_job

        case_path = Path(case_session.case_path)
        prepared = PreparedGeometryStore(case_path).current()
        reference = getattr(prepared, 'reference', None) or prepared
        bbox = None
        if prepared is not None:
            from foammesh.core.facade.domain_operations import (
                _prepared_bbox)
            bbox = _prepared_bbox(prepared)
        return session_job(
            case_session.state.db, bbox, case_path,
            prepared_geometry=reference, profile=profile,
            intent=derive_page_intent(
                case_session.state.db, bbox, case_path,
                prepared_geometry=reference, profile=profile, only=only,
                without=RUN_ONLY))

    def look() -> dict:
        """DP-8351. The job of what makes the model alone: the healing, the
        kind of case and the outer domain, or no domain where that is what
        is refused."""
        model = ('healing', 'dimensionality', 'farfield')
        try:
            return job(only=model)
        except Exception:                                # noqa: BLE001
            return job(only=model[:2])

    def names() -> dict:
        """DP-8028. ``{patch_uuid: name}`` the next mesh gives each surface:
        the names of the Geometry page, where two files may both hold a
        ``face0`` and one of them is shown and meshed as ``face01``."""
        from foammesh.core.facade.domain_operations import (
            _names_in_the_mesh)
        return {token: written for token, (_shown, written)
                in _names_in_the_mesh(case_session).items()}

    read.job = job
    read.look = look
    read.names = names
    return read


def register_controller(case_session, controller) -> None:
    """Let the local API and the window share one controller per project."""
    case_session.gmsh_generate_controller = controller


def registered_controller(case_session):
    return getattr(case_session, 'gmsh_generate_controller', None)


def controller_for_case_session(case_session) -> GenerateController:
    """The project's controller: the window's when it registered one, else a
    controller made here from the same inputs the window gives it."""
    controller = registered_controller(case_session)
    if controller is not None:
        return controller
    case_path = Path(case_session.case_path)
    controller = GenerateController(
        case_path,
        geometry_paths=lambda: geometry_paths_from_prepared(case_path),
        intent=page_intent_reader(case_session),
        **stored_inputs_reader(case_session))
    register_controller(case_session, controller)
    return controller


def require_picked_bodies(rows, case_path, field_id: str, refused,
                          db=None) -> None:
    """DP-7581. Refuse rows whose tags moved to another body, as a run does.
    *db*: the project, for how its bodies are read (DP-8221)."""
    from .picked_bodies import bodies_of_case, refusal

    reason = refusal(rows, bodies_of_case(case_path, db),
                     field_id) if rows else ''
    if reason:
        raise refused(reason)


def geometry_of(case_session):
    """DP-7976. The geometry of an open project as it is now, as a model read
    from it to pick in is numbered (:class:`picked_bodies.DrawnFrom`)."""
    from foammesh.core.facade import FIELD_REGISTRY
    from foammesh.core.facade.field_adapters import read_value
    from foammesh.core.geometry.store import GeometryArtifactStore, STAND_IN
    from .picked_bodies import DrawnFrom, bodies_of_case

    opened = getattr(registered_controller(case_session), 'opened_files', ())
    if opened:
        # A file the user opened is the model, whatever the case holds.
        return DrawnFrom((), False, repr(('opened', opened)))
    case_path = Path(case_session.case_path)
    bodies = bodies_of_case(case_path, case_session.state.db)
    configuration = case_session.configuration()
    healing = {path: str(read_value(configuration, path))
               for path in FIELD_REGISTRY.storage_map().values()
               if path.startswith('gmsh/healing/')}
    overrides = read_value(configuration, FIELD_REGISTRY.get(
        catalogue.OVERRIDES_FIELD).storage_path) or ''
    try:
        reading = sorted((str(name), repr(value)) for name, value in
                         stored_overrides(overrides).items()
                         if str(name).startswith('Geometry.'))
    except catalogue.OptionRefusal:
        reading = []
    reading = repr((sorted(healing.items()), reading))
    store = GeometryArtifactStore(case_path)
    entries = store.entries()
    # DP-8105. The solid that only stands for a model made with Build solid
    # comes with Preparation: that model is what it was.
    stands = entries and all(entry.get(STAND_IN) for entry in entries)
    return DrawnFrom(
        bodies, bool(read_value(configuration, 'gmsh/healing/healShapes')),
        repr((None, (), reading) if stands or not entries else
             (store.geometry_fingerprint(), bodies, reading)), reading)


def stored_inputs_reader(case_session) -> dict:
    """The stored Options-panel values, size fields, point sizes and entity
    controls of an open project, as the callables the controller takes.

    Plan 48 FIX3 (DP-4009). The window hands the controller these from its
    client; a controller made without a window (the local API, a script) got
    none, so the session ran without them while the batch run applied them.
    This reads the same fields from the project's own configuration.
    """
    from foammesh.core.facade import FIELD_REGISTRY
    from foammesh.core.facade.field_adapters import read_value

    def values(ids) -> dict:
        try:
            configuration = case_session.configuration()
            return {i: read_value(configuration,
                                  FIELD_REGISTRY.get(i).storage_path)
                    for i in ids}
        except Exception:                                # noqa: BLE001
            return {}

    def project():
        return getattr(getattr(case_session, 'state', None), 'db', None)

    def raw(field_id):
        return getattr(values((field_id,)).get(field_id), 'value',
                       values((field_id,)).get(field_id))

    def overrides():
        return raw(catalogue.OVERRIDES_FIELD) or ''

    def fields(rows=None):
        from . import field_catalogue as fc
        stored = values((fc.FIELD_ID, 'gmsh.global_sizing.surface',
                         'gmsh.global_sizing.volume'))
        plain = {k: getattr(v, 'value', v) for k, v in stored.items()}
        # Plan 48 GM8 (DP-4764): a moved or copied project folder reads its
        # size data from its own gmsh/size_data/.
        if rows is None:
            rows = fc.rows_from_text(plain.get(fc.FIELD_ID))
        case_path = getattr(case_session, 'case_path', None)
        if case_path is not None:
            rows = fc.rebase_size_data(rows, case_path)
            require_picked_bodies(rows, case_path, fc.FIELD_ID,
                                  fc.FieldRefusal, project())
        return fc.validate(
            rows, surface_algorithm=str(
                plain.get('gmsh.global_sizing.surface') or ''),
            volume_algorithm=str(
                plain.get('gmsh.global_sizing.volume') or '')).to_list()

    def point_sizes():
        from . import point_sizes as points
        return points.validate(
            points.rows_from_text(raw(points.FIELD_ID))).to_list()

    def entities():
        from . import entity_controls as entity
        rows = entity.rows_from_text(raw(entity.FIELD_ID))
        case_path = getattr(case_session, 'case_path', None)
        if case_path is not None:
            require_picked_bodies(rows, case_path, entity.FIELD_ID,
                                  entity.EntityRefusal, project())
        return entity.validate(rows).to_list()

    return {'overrides': overrides, 'fields': fields,
            'point_sizes': point_sizes, 'entities': entities}
