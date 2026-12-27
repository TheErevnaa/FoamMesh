"""Mount Meshing Method and the selected engine's task branch in the shell.

Plan 17 §5.1 places Meshing Method immediately after the repair decision, and
populates only the selected engine's downstream tasks beneath it. SH8 forbids
giving those tasks numeric ``Step`` values, so the node and its children are
token-routed and this module owns them end to end: tree nodes, content pages,
and the routing between them.

The pages are built lazily. ``EngineBranchView`` queries the facade on
construction, and no case exists when ``MainWindow`` is first assembled.
"""
from __future__ import annotations

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QMenu

from foammesh.core.engine.contracts import TaskState
from foammesh.core.workflow.step_tabs import (  # noqa: F401
    HOSTED_ROW_TITLE, HOSTED_TASKS, ROW_TASKS)
from foammesh.db.configurations_schema import Step
from .navigation_view import BASE_LABEL_ROLE, TOKEN_ROLE, WorkflowRowState
from widgets.async_dialog import popupMenu


#: Token for the mesher's band (once the Mesh setup node). Plan 54 R5: the
#: band is no longer a step; routing to it opens the first open engine row. The string is unchanged from when the
#: row was called Meshing Method: it is persisted in every saved case through
#: `routeMemo`, so renaming it would strand them.
METHOD_TOKEN = 'meshing_method'
#: Prefix for engine task child routes.
TASK_TOKEN_PREFIX = 'engine_task:'

#: Plan 32 W1. Routes that used to be outline rows of their own and are now
#: bands of a shared page. A saved `routeMemo`, a reopened case and the
#: strict-GUI harness all address rows by token, so the tokens keep answering
#: -- with the page that now asks what the deleted row asked.
#:
#: A `None` value means the token is served by a numbered step page rather
#: than by this branch; it is not a route of this branch and `route` refuses
#: it, which is what sends the caller to `Step.GEOMETRY_REPAIR` instead.
LEGACY_TOKEN_ALIASES = {
    'workflow.mesh.intent': METHOD_TOKEN,        # was `1. Mesh intent`
    'preferences.execution': METHOD_TOKEN,       # was `2. Execution`
    # Plan 33 CURVE-06. Hosted on `Size fields` as the edge control section:
    # one question -- where is the mesh finer than the global size -- asked
    # on one step. A case saved while the curve row was open reopens on the
    # step that now holds the table.
    TASK_TOKEN_PREFIX + 'gmsh.curve_controls':
        TASK_TOKEN_PREFIX + 'gmsh.global_sizing',
    # Plan 54 W2 (Q8). Gmsh's `Edit geometry` row is merged away: the import
    # and healing values are asked on Preparation, and picking, groups, build
    # and import are sections of `1. Geometry`. Neither task has a row, so a
    # case saved on either reopens on the numbered step that hosts it.
    TASK_TOKEN_PREFIX + 'gmsh.describe_geometry': None,
    TASK_TOKEN_PREFIX + 'gmsh.geometry': None,
    # Plan 41 GN18 (section 4.1, row 2). Global sizing, the size fields and
    # the curve controls are one row, `Sizing`; a case saved while the size
    # fields row was open reopens on the row that now holds them.
    TASK_TOKEN_PREFIX + 'gmsh.size_fields':
        TASK_TOKEN_PREFIX + 'gmsh.global_sizing',
    # Plan 50 IP25 (DP-6380). Surface features, Castellation and Snap are
    # one row, `Refinement`; a case saved on the Castellation or the Snap row
    # reopens on the row that now holds their settings.
    TASK_TOKEN_PREFIX + 'snappy.castellation':
        TASK_TOKEN_PREFIX + 'snappy.surface_features',
    TASK_TOKEN_PREFIX + 'snappy.snap':
        TASK_TOKEN_PREFIX + 'snappy.surface_features',
}

#: Plan 54 W2. The numbered step that hosts a retired row's questions, for a
#: caller that addresses the row by its old token (`window.navigate`).
HOSTED_STEPS = {
    TASK_TOKEN_PREFIX + 'gmsh.describe_geometry': Step.GEOMETRY_REPAIR,
    TASK_TOKEN_PREFIX + 'gmsh.geometry': Step.GEOMETRY,
}

#: Plan 54 W3 (Q9). Rows shown only when the model needs them: the row's
#: task -> the row whose press settles it while it is hidden. A hidden row's
#: tasks go behind its host's press, exactly as a substep's do, so an
#: optional step nobody is shown is still settled (recorded as a skip).
CONDITIONAL_ROWS: dict[str, dict[str, str]] = {
    'gmsh': {'gmsh.periodic': 'gmsh.boundary_layers'},
}

#: The conditional rows hidden just now, as ``(engine_id, task_id)``. One
#: window shows one case, and `MeshingMethodBranch._syncChildren` writes this
#: from that case each time it paints the outline; `row_tasks`, `owning_row`
#: and `substep_tasks` read it, so the footer, the status sentences and the
#: outline agree about which rows exist.
_hidden_rows: set[tuple[str, str]] = set()


def set_row_hidden(engine_id: str, task_id: str, hidden: bool) -> bool:
    """Hide or show a conditional row; True when that changed anything."""
    if task_id not in (CONDITIONAL_ROWS.get(engine_id) or {}):
        return False
    key = (engine_id, task_id)
    if hidden == (key in _hidden_rows):
        return False
    if hidden:
        _hidden_rows.add(key)
    else:
        _hidden_rows.discard(key)
    return True


def row_hidden(engine_id: str, task_id: str) -> bool:
    return (engine_id, task_id) in _hidden_rows


def effective_rows(engine_id: str) -> dict[str, tuple[str, ...]]:
    """`ROW_TASKS` of the engine with every hidden conditional row folded
    into the row that hosts it."""
    rows = ROW_TASKS.get(engine_id) or {}
    hidden = [task for task in (CONDITIONAL_ROWS.get(engine_id) or {})
              if (engine_id, task) in _hidden_rows and task in rows]
    if not hidden:
        return rows
    folded = {row: entry for row, entry in rows.items() if row not in hidden}
    for task in hidden:
        host = CONDITIONAL_ROWS[engine_id][task]
        if host in folded:
            folded[host] = folded[host] + rows[task]
        else:
            folded[task] = rows[task]
    return folded


#: What the first engine row is numbered. The two rows above it are the
#: shared ones -- `1. Geometry`, `2. Preparation` -- so the engine rows
#: continue the count the outline already started rather than sitting under
#: it unnumbered. Plan 54 W1/R5: `3. Mesh setup` is no longer a step (its
#: questions are in Mesh settings… and on the Sizing step), so the engine's
#: first row is 3.
ROW_NUMBER_BASE = 3

#: Plan 32 §4.2/§4.3's other column: what the forward button says on each row,
#: and what it says about itself when the pointer rests on it.
#:
#: Beside ROW_TASKS because it is the same decision seen from the footer: a row
#: is the set of tasks one press settles, and the label is the name of that
#: press. Keeping the two apart is how `Run this step` came to stand over nine
#: different acts -- the footer had its own vocabulary, three words wide, and
#: nothing tied it to what the press actually did.
#:
#: The ampersands are written singly. `&` is Qt's mnemonic marker, so the
#: reader of this table sees the label as the user reads it and the doubling
#: happens once, at the button, in `StepManager._updateWizardActions`.
PROCEED_LABELS: dict[str, dict[str, tuple[str, str]]] = {
    'snappy': {
        'snappy.domain_regions': (
            'Proceed',
            'Saves the domain and its regions, then opens the next step'),
        'snappy.base_grid': (
            'Generate grid & Proceed',
            'Makes the base grid, then opens the next step'),
        'snappy.surface_features': (
            'Refine & Proceed',
            'Extracts the feature edges, runs the castellation and the snap '
            'passes and measures snap fidelity, then opens the next step'),
        'snappy.layers': (
            'Apply layers & Proceed',
            'Runs the layer addition pass, then opens the next step'),
        'snappy.qa': (
            'Check & Proceed',
            'Runs checkMesh and the qualification checks, then opens the '
            'next step'),
        'common.export': (
            'Export',
            'Writes the mesh to the destination this step names'),
    },
    'gmsh': {
        'gmsh.global_sizing': (
            'Proceed',
            'Saves the global sizing, the size fields and the edge controls, '
            'then opens the next step'),
        'gmsh.volume_controls': (
            'Proceed',
            'Saves these volume controls, or records a skip when there are '
            'none'),
        'gmsh.boundary_layers': (
            'Proceed',
            'Saves this layer specification, or records a skip when layers '
            'are off'),
        'gmsh.periodic': (
            'Proceed',
            'Saves these periodic pairs, or records a skip when there are '
            'none'),
        'gmsh.compute': (
            'Generate & Proceed',
            'Runs Gmsh and publishes the mesh, then opens the next step'),
        'gmsh.qa': (
            'Check & Proceed',
            'Runs checkMesh and the qualification checks, then opens the '
            'next step'),
        'common.export': (
            'Export',
            'Writes the mesh to the destination this step names'),
    },
}

#: What the footer says where this table has nothing to say -- the method
#: page, the three shared rows above the engine, a token for a task no row
#: owns. `Proceed` is the honest name for a press that saves a form and opens
#: the next one, which is what all of those do.
DEFAULT_PROCEED: tuple[str, str] = (
    'Proceed', 'Save this step and open the next one')

#: Plan 40 UXA4 (#24). What the footer says on a page with nothing to set.
CONTINUE: tuple[str, str] = (
    'Continue', 'Nothing is set on this step; open the next one')

#: Plan 44 MF18 K4. What the footer says on a row whose result is locked: the
#: step is finished and read-only, so the press runs and saves nothing and
#: only opens the next row. The act-naming labels above stay for every row
#: that is not locked (DP-238, Plan 40 UXA4). Export is never answered with
#: it, because its press writes the files again.
LOCKED_NEXT: tuple[str, str] = (
    'Next', 'This step is finished and locked; open the next one. Unlock it '
    'to change its settings')


#: DP-8017. A row that is finished and not locked (Run to end locks none, nor
#: does an unlock without a change): the press runs nothing either.
FINISHED_NEXT: tuple[str, str] = (
    'Next', 'This step is finished and nothing on it has changed; open the '
    'next one')


def row_tasks(engine_id: str, task_id: str) -> tuple[str, ...]:
    """Every task one press on ``task_id``'s row settles, in order.

    Asked of a substep it answers the row that owns it, because that is the
    press that settles the substep. Asked of anything this map does not know
    -- an engine with no map, a task added to a descriptor and to no row --
    it answers with the task alone, which is what the outline did for every
    task before the map existed.
    """
    rows = effective_rows(engine_id)
    entry = rows.get(task_id)
    if entry is not None:
        return entry
    owner = owning_row(engine_id, task_id)
    if owner is not None:
        return rows[owner]
    return (task_id,)


def row_locked(branch, engine_id: str, row: str) -> bool:
    """True when ``row``'s page is result-locked (finished, its settings
    read-only) and the press would settle nothing on it: every other task the
    row's press settles is locked or already accepted, so the press only opens
    the next row (Plan 44 MF18 K4). A branch that cannot say is taken to be
    unlocked, so the act-naming label stays."""
    locked = getattr(branch, 'resultLocked', None)
    accepted = getattr(branch, 'is_accepted', None)
    if not callable(locked):
        return False
    try:
        if not locked(row):
            return False
        return all(bool(locked(task)) or (
            callable(accepted) and bool(accepted(task)))
            for task in row_tasks(engine_id, row))
    except Exception:                                        # noqa: BLE001
        return False


def holds_nothing_back(task_id: str, info: dict, state) -> bool:
    """DP-8003, DP-8017. Whether ``task_id``, settled by the press of another
    task's row, leaves that row finished though it is open itself.

    That is an optional check (the native fidelity reading on Gmsh). A run
    leaves it ready the first time and stale from then on; the mesh of the row
    is made either way. The outline and the button both ask here. One that
    failed is news the row carries.
    """
    from foammesh.core.facade.domain_operations import CHECK_TASK_OPERATIONS

    return (task_id in CHECK_TASK_OPERATIONS
            and str(info.get('cardinality') or '').endswith('optional')
            and state not in (TaskState.FAILED, TaskState.FAILED.value))


def row_finished(branch, engine_id: str, row: str) -> bool:
    """DP-8017. Whether the press on ``row`` would run nothing: every task it
    settles is accepted (``StepManager._settleTask``) and nothing typed on the
    page is left to save. A skipped step that has questions of its own is not
    taken for done: the press asks whether they were answered since.

    A check of the row that holds nothing back is not counted. MEASURED in
    the window: Run to end leaves the fidelity reading of the Gmsh mesh to
    this press, so the step never read finished after it."""
    from foammesh.view.workflow_controls.configured import CONFIGURED_PATHS

    accepted = getattr(branch, 'is_accepted', None)
    if not callable(accepted):
        return False
    try:
        page = branch.page(row)
        if getattr(page, 'save_pending', getattr(page, 'is_dirty', False)):
            return False
        return all(bool(accepted(task)) and not (
            task in CONFIGURED_PATHS
            and branch.task_state(task) == 'skipped')
            for task in row_tasks(engine_id, row)
            if task == row or not holds_nothing_back(
                task, branch.task_info(task), branch.task_state(task)))
    except Exception:                                        # noqa: BLE001
        return False


def owning_row(engine_id: str, task_id: str) -> str | None:
    """The row whose press settles ``task_id``, or ``None`` if no row does."""
    for row, entry in effective_rows(engine_id).items():
        if task_id in entry:
            return row
    return None


def visible_title(engine_id: str, task_id: str, titles: dict) -> str:
    """The name of the outline row a sentence may use for ``task_id``.

    A task folded into another row's press, or hosted on Preparation, has no
    row, and a status line that names it names a step the outline does not
    show. Such a task is called by the row that settles it; every other task
    keeps its own title.
    """
    if task_id in HOSTED_TASKS:
        return HOSTED_ROW_TITLE
    owner = owning_row(engine_id, task_id) or task_id
    return str(titles.get(owner) or titles.get(task_id) or owner)


def visible_titles(engine_id: str, task_ids, titles: dict) -> list[str]:
    """`visible_title` of each id, in order, each row named once."""
    names: list[str] = []
    for task_id in task_ids:
        name = visible_title(engine_id, task_id, titles)
        if name not in names:
            names.append(name)
    return names


def _refreshHistoryMenu(*_args) -> None:
    """DP-6678. Ask the window to read the Edit menu's Undo and Redo again.

    Looked up through ``app.window``: this module is mounted in windows a
    test assembles without one, and there is then nothing to refresh.
    """
    from foammesh.app import app
    refresh = getattr(getattr(app, 'window', None), '_scheduleMenuRefresh',
                      None)
    if not callable(refresh):
        return
    try:
        refresh()
    except RuntimeError:                 # the window is being torn down
        pass


def substep_tasks(engine_id: str) -> frozenset[str]:
    """Every task that is settled by another row's press, so has no row."""
    rows = effective_rows(engine_id)
    return frozenset(task_id
                     for entry in rows.values()
                     for task_id in entry[1:])


#: How an engine task state renders in the navigation tree.
#:
#: Module level rather than inline so it can be asserted exhaustive: the lookup
#: falls back to ``AVAILABLE``, which for an evidenced or waived gate would
#: render finished work as unstarted and leave the row enabled. A state missing
#: here is a silent presentation bug, so a test checks the whole enum is
#: covered.
TASK_ROW_STATE = {
    TaskState.LOCKED: WorkflowRowState.LOCKED,
    TaskState.READY: WorkflowRowState.AVAILABLE,
    TaskState.EDITING: WorkflowRowState.CURRENT,
    # R94. Not COMPLETED: the settings exist, the stage has not run.
    TaskState.CONFIGURED: WorkflowRowState.CONFIGURED,
    # A running stage has its own mark. It used to share CURRENT with "the
    # row you are standing on", so the outline could not say which of the two
    # it meant.
    TaskState.RUNNING: WorkflowRowState.RUNNING,
    TaskState.PASSED: WorkflowRowState.COMPLETED,
    TaskState.WARNING: WorkflowRowState.WARNING,
    TaskState.FAILED: WorkflowRowState.FAILED,
    TaskState.SKIPPED: WorkflowRowState.SKIPPED,
    TaskState.STALE: WorkflowRowState.STALE,
    # Evidence exists; the mesh was measured, not approved (Plan 23 §8.5).
    TaskState.COMPLETED: WorkflowRowState.EVIDENCED,
    TaskState.WAIVED: WorkflowRowState.WAIVED,
}

#: How bad a row state is, for the fold that carries a member state up into
#: the row that owns it. DP-259 folded FAILED and nothing else, so a member
#: left STALE or WARNING never reached the line the reader reads (DP-272).
#:
#: RUNNING is in the table without being foldable, and that is the whole
#: reason the table exists. MEASURED: `EngineWorkflowGraph.configure`
#: invalidates the descendants of the task it configures, so the press that
#: re-runs a settled row stales every member of it before the run starts --
#: `10. Generate mesh` read `running` with `gmsh.publish` reading `stale` at
#: the same instant. What is happening now outranks a record of what was.
#: FAILED stays above it: DP-259 folded a failure past every row state but
#: LOCKED, and nothing measured here is an argument for folding it less.
ROW_STATE_FOLD_RANK = {
    WorkflowRowState.WARNING: 1,
    WorkflowRowState.STALE: 2,
    WorkflowRowState.RUNNING: 3,
    WorkflowRowState.FAILED: 4,
}

#: The member states a row repeats. A member that is merely running, ready or
#: locked is the ordinary middle of a press and says nothing the row has to
#: carry; these three are news.
FOLDED_MEMBER_STATES = (TaskState.FAILED, TaskState.STALE, TaskState.WARNING)


def step_to_mesh_again(branch, token: str) -> tuple[str, str] | None:
    """``(token, name)`` of the row that makes the mesh, on a check row of a
    case whose mesh is gone (DP-7719); else ``None``."""
    ask = getattr(branch, 'stepToMesh', None)
    if not callable(ask) or not str(token).startswith(TASK_TOKEN_PREFIX):
        return None
    engine_id = str(getattr(branch, 'engine_id', '') or '')
    task_id = str(token)[len(TASK_TOKEN_PREFIX):]
    if not str(owning_row(engine_id, task_id) or '').endswith('.qa'):
        return None
    made_by = ask()
    row = owning_row(engine_id, made_by) if made_by else None
    if not row:
        return None
    name = str((branch.visibleTitles([row]) or [row])[0])
    return TASK_TOKEN_PREFIX + row, name


def how_to_mesh_again(branch, name: str) -> str:
    """DP-8279. What to do on the step ``step_to_mesh_again`` names: unlock it
    only when it is done."""
    if branch.stepToMesh() == branch.lostMeshStep():
        return f'Unlock {name} and make the mesh again.'
    return f'{name} is the next step to make it: run it.'


class MeshingMethodBranch(QObject):
    """Owns the Meshing Method node, its engine pages, and their routing."""

    pageRequested = Signal(object)
    #: Plan 54 W1. The case's mesher changed (the branch read a new engine).
    engineChanged = Signal(str)
    #: Plan 37 UF5 DP-1084. The engine branch's set of result-locked tasks
    #: changed (an unlock, an undo, or a run that published a stage).
    resultLocksChanged = Signal()
    #: DP-7850. The task rows of the outline were painted again.
    rowsSynced = Signal()
    #: DP-7867. As the engine branch's.
    editsChanged = Signal()

    #: Plan 32 §7.3. Off, for everybody, unless something turns it on.
    #:
    #: The strict-GUI harness and the UX audit walk every row of a fresh case
    #: on purpose, so they get a door through the lock; nothing under `src`
    #: touches it, and `tests/unit/test_the_harness_bypass_is_the_only_bypass`
    #: is what keeps that true. A class attribute rather than a constructor
    #: argument because the two call sites arm it around one act and put it
    #: straight back, and a window that was never told anything must refuse.
    lockBypass = False

    def __init__(self, ui, navigation, client_factory, *, parent=None):
        super().__init__(parent)
        self._ui = ui
        self._navigation = navigation
        self._client_factory = client_factory
        #: Engine id -> awaitable running that engine's complete mesh; handed
        #: to the branch view when it is built (see EngineBranchView).
        self.pipeline_runners: dict = {}
        #: Engine id -> awaitable writing that engine's dictionaries; handed
        #: to the branch view with the runners above (DP-256).
        self.stage_dictionaries: dict = {}
        self._methodPage = None
        self._branch = None
        self._currentToken = METHOD_TOKEN
        # Anchored on Repair, the last numbered stage the outline owns, and
        # numbered in sequence with it: an unnumbered row wedged between step 2
        # and step 3 is a numbering that describes no order.
        #
        # R10/R13. These used to be 4/5/6, anchored on a top-level `3. Region`
        # row that the wizard skipped and that stayed lock-greyed for a whole
        # run while regions were being created on this branch's own
        # `Domain & Regions` child. That row is gone, so the numbering now
        # counts the stages the wizard actually walks.
        # Plan 32 section 4.1. The one decision that shapes the workflow is
        # asked once, on this node, and it is anchored on Geometry rather than
        # on Repair: you choose the method for a geometry you have loaded, and
        # what you then have to prepare depends on the method you chose. So
        # the outline reads Geometry, Mesh setup, Preparation.
        #
        # R209 put two further rows above Geometry -- `1. Mesh intent`, which
        # asked which solver the mesh was for, and `2. Execution`, which asked
        # how much of the machine a run could have. The first asked the same
        # question this node asks, with a second radio group writing the same
        # field; the second held thirteen settings that all have working
        # defaults. Both are bands of this node's page now (see
        # LEGACY_TOKEN_ALIASES), and neither is a step.
        # Plan 42 SG8 (D1). The engine is chosen after Preparation, so the
        # node is anchored on Preparation; since Plan 54 R5 the outline reads
        # `1. Geometry`, `2. Preparation`, then the engine rows from 3.
        # Import, surface names and Preparation are the same for both
        # engines because nothing has been chosen when they are walked. The
        # token is unchanged, so a saved `routeMemo` still finds the node.
        # Plan 54 W1/R5. The node is the mesher's band, unnumbered and not a
        # step: the ribbon and the palette list its rows, never the node.
        self._node = navigation.installBranchNode(
            self.tr('Mesher'), METHOD_TOKEN, Step.GEOMETRY_REPAIR)
        navigation.branchRequested.connect(self._onBranchRequested)
        # Plan 37 UF5 DP-1043. A locked step is unlocked from its own row:
        # right-click, "Unlock and discard later results...". The outline is
        # the navigation's widget; the menu is this branch's, because the
        # rows it acts on are.
        tree = getattr(navigation, '_tree', None)
        if tree is not None and hasattr(tree, 'customContextMenuRequested'):
            tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            tree.customContextMenuRequested.connect(self._onOutlineMenu)
        # Plan 43 LY2. The step ribbon's right-click opens the same menu.
        ribbon_menu = getattr(navigation, 'rowMenuRequested', None)
        if ribbon_menu is not None:
            ribbon_menu.connect(self._onRibbonMenu)

    # -- lazy construction ------------------------------------------------- #

    @property
    def methodPage(self):
        """Plan 54 R5. There is no Mesh setup page any more; always None.
        Kept so callers reading it through ``getattr`` keep working."""
        return None

    @property
    def branch(self):
        return self._branch

    def isLoaded(self) -> bool:
        return self._branch is not None

    @property
    def currentToken(self) -> str:
        return self._currentToken

    def forgetRoute(self) -> None:
        """DP-6740. A closed case's row is not the next case's row.

        The token is this window's memory of the last branch row it routed
        to, and it outlived the case: a snappy leg ended on its Export row,
        and the Gmsh case opened next in the same window began with that
        token. A case that opens starts from the mesher's band (its first
        open row) until it routes.
        """
        self._currentToken = METHOD_TOKEN

    def reconcileWithShownPage(self, adopt: bool = False) -> str:
        """DP-6740. The row of the page the branch shows, as a token.

        Asked only while the branch is the page on screen (the footer and its
        press). The remembered token and the branch's own page can part: a
        Gmsh leg run after a snappy leg in the same window stood on the
        Export page, under the Export row, with the token still naming the
        finished and locked Quality row, so the footer read "Next" and its
        press settled Quality again instead of exporting. The page on screen
        is the row the press belongs to: when the token names a different
        row, the page's token is returned, and with ``adopt`` (the press)
        the remembered token is brought to it. A token that names the same
        row (a substep, a hosted task) is kept as it is. The footer only
        reads, so a refresh that has not yet put the branch back on its row
        does not lose the row it is to be put back on.
        """
        token = self._currentToken
        branch = self._branch
        current = getattr(branch, 'currentTask', None)
        if not callable(current):
            return token
        try:
            shown = str(current() or '')
        except Exception:                                    # noqa: BLE001
            return token
        if not shown:
            return token
        engine_id = str(getattr(branch, 'engine_id', '') or '')
        if str(token).startswith(TASK_TOKEN_PREFIX):
            named = self.resolveToken(token) or ''
            task_id = str(named)[len(TASK_TOKEN_PREFIX):]
            host = getattr(branch, 'hostTask', None)
            try:
                hosted = host(task_id) if callable(host) else task_id
            except Exception:                                # noqa: BLE001
                hosted = task_id
            if task_id and (hosted == shown or (
                    owning_row(engine_id, task_id) or task_id) == (
                    owning_row(engine_id, shown) or shown)):
                return token
        if adopt:
            self._currentToken = TASK_TOKEN_PREFIX + shown
        return TASK_TOKEN_PREFIX + shown

    def proceedLabel(self, token: str) -> tuple[str, str]:
        """What the forward button says on ``token``'s row, and why.

        Answered here because the row is a fact about the engine's workflow,
        not about the wizard shell: the same token has to give the same answer
        whether the footer, a test or a screenshot harness asks. A substep is
        answered by the row whose press settles it -- `row_tasks` does that --
        so a token left pointing at a folded-away task still labels the button
        with the act the press performs rather than falling back to the
        generic word.

        Unknown engine, unknown task, the method page: `DEFAULT_PROCEED`.
        Refusing to answer is not available to a button that has to carry
        some text.
        """
        if not token.startswith(TASK_TOKEN_PREFIX):
            return DEFAULT_PROCEED
        engine_id = str(getattr(self._branch, 'engine_id', '') or '')
        rows = PROCEED_LABELS.get(engine_id)
        if not rows:
            return DEFAULT_PROCEED
        task_id = token[len(TASK_TOKEN_PREFIX):]
        row = owning_row(engine_id, task_id) or task_id
        label = rows.get(row, DEFAULT_PROCEED)
        # Plan 44 MF18 K4. A locked row's press only opens the next row.
        if row in rows and row != 'common.export' and row_locked(
                self._branch, engine_id, row):
            return LOCKED_NEXT
        # DP-7719. Nothing to check: the press opens the step that makes it.
        maker = step_to_mesh_again(self._branch, token)
        if maker:
            return (f'Go to {maker[1]}',
                    'This case has no mesh to check. '
                    + how_to_mesh_again(self._branch, maker[1]))
        if (label[0] != DEFAULT_PROCEED[0] and row != 'common.export'
                and row_finished(self._branch, engine_id, row)):
            return FINISHED_NEXT
        # Plan 40 UXA4 (#24). A page with nothing to set says *Continue*: the
        # press saves nothing and opens the next row.
        if label[0] == DEFAULT_PROCEED[0] and self._nothingToSet(task_id):
            return CONTINUE
        return label

    def _nothingToSet(self, task_id: str) -> bool:
        """True when the task's page is a task page with no field and no
        panel on it. A page that cannot say is taken to have something."""
        page = getattr(self._branch, 'page', None)
        page = page(task_id) if callable(page) else None
        has = getattr(page, 'hasEditsToCommit', None)
        try:
            return bool(callable(has) and not has())
        except Exception:                                    # noqa: BLE001
            return False

    def load(self) -> bool:
        """Build or refresh the pages once a case is open."""
        client = self._client_factory()
        if client is None:
            return False
        try:
            # A client exists from startup, but its case session attaches only
            # when a project opens; clicking the node before that must leave a
            # usable shell rather than raise.
            client.case_id
        except Exception:
            return False
        if self._branch is None:
            # Plan 54 R5. No Mesh setup page is built: target, mesher, size
            # and resources are in Mesh settings… (the step bar's header).
            from .engine_branch import EngineBranchView
            self._branch = EngineBranchView(client, self._ui.content)
            self._branch.pipeline_runners = dict(self.pipeline_runners)
            self._branch.stage_dictionaries = dict(self.stage_dictionaries)
            # Plan 32 §7.3. The branch enforces the same lock on its own task
            # list, so it has to be told the same answer about the bypass. A
            # harness that armed the flag before the pages existed would
            # otherwise have armed only half of the door.
            self._branch.lockBypass = self.lockBypass
            self._ui.content.addWidget(self._branch)
            self._branch.engineChanged.connect(self._onBranchEngineChanged)
            # Task acceptance/revert must re-sync the tree labels and lock
            # state; without this the navigation goes stale until an engine
            # switch or full reload.
            self._branch.taskChanged.connect(lambda _tid: self._syncChildren())
            # DP-6678. A recorded transition is a step of the undo history
            # ("Accept Periodic", after the page's own edit); the Edit
            # menu's Undo names the newest step, so it is read again.
            self._branch.taskChanged.connect(_refreshHistoryMenu)
            # DP-6664. The row of the stage a run is in opens while it runs.
            running = getattr(self._branch, 'runningRowChanged', None)
            if running is not None:
                running.connect(lambda _tid: self._syncChildren())
            self._branch.resultLocksChanged.connect(self.resultLocksChanged)
            self._branch.editsChanged.connect(self.editsChanged)
        else:
            self._branch.refresh()
        self._labelBand()
        self._syncChildren()
        return True

    @property
    def _layerPanels(self) -> list:
        """Plan 42 SG6. The Gmsh per-patch layer panels that may hold ghosts."""
        if self._branch is None:
            return []
        from foammesh.view.gmsh_workflow.layer_stacks_panel import (
            LayerStacksPanel)
        return list(self._branch.findChildren(LayerStacksPanel))

    def _clearEngineOverlays(self) -> None:
        """Plan 42 SG6 (defect 8). The layer ghosts and the check highlights
        belong to the engine that drew them: an engine switch clears both."""
        for panel in self._layerPanels:
            try:
                panel.clearPreview()
            except RuntimeError:
                pass
        from foammesh.app import app
        window = getattr(app, 'window', None)
        control = getattr(window, 'displayControl', None)
        info_of = getattr(control, 'meshQualityInfo', None)
        if info_of is None:
            return
        try:
            info = info_of()
            if info.isHighlighting():
                info.clearHighlight()
        except Exception:                                    # noqa: BLE001
            pass

    def _labelBand(self) -> None:
        """Plan 54 R5. The band carries the mesher's name, unnumbered."""
        node = getattr(self, '_node', None)
        if node is None:
            return
        engine = str(getattr(self._branch, 'engine_id', '') or '')
        if engine and engine != 'unselected':
            from foammesh.core.case import route as case_route
            label = case_route.display_name(engine)
        else:
            label = self.tr('Mesher')
        try:
            node.setText(label)
            node.setData(label, BASE_LABEL_ROLE)
            node.setAccessibleText(label)
        except RuntimeError:
            pass

    def _onBranchEngineChanged(self, engine_id: str) -> None:
        """Plan 54 W1. The branch read a new mesher (Change mesher…, the
        prompt on an old case, an undo): clear the old engine's overlays,
        relabel the band, renumber the rows and say so."""
        MeshingMethodBranch._clearEngineOverlays(self)
        self._labelBand()
        self._syncChildren()
        self.engineChanged.emit(str(engine_id or ''))

    def _onEngineChanged(self, _engine_id: str) -> None:
        # Switching engines replaces the visible branch; the previous engine's
        # state is retained by the facade, not by these widgets.
        MeshingMethodBranch._clearEngineOverlays(self)
        self._branch.refresh()
        self._syncChildren()

    def _syncChildren(self) -> None:
        if self._branch is None:
            return
        # An engine with no map in `ROW_TASKS` -- none is chosen yet, or one
        # arrived after this module -- folds no rows away and numbers what it
        # has, rather than emptying the outline or raising inside a repaint.
        engine_id = str(getattr(self._branch, 'engine_id', '') or '')
        self._syncConditionalRows(engine_id)
        substeps = substep_tasks(engine_id)
        entries = []
        graph = self._branch.graph
        number = ROW_NUMBER_BASE
        for task in self._branch.workflow_tasks:
            task_id = task.get('task_id')
            # Plan 30 WP-09 (F-17). One page system: a task is in the tree if
            # and only if the engine branch has a page for it. This used to
            # consult a hand-written table in StepManager as well, which meant
            # the tree could disagree with the workflow descriptor in two
            # directions at once; that table is gone.
            has_page = getattr(self._branch, 'hasPage', None)
            if (not has_page(task_id) if has_page is not None
                    else self._branch.page(task_id) is None):
                continue
            # Plan 32 section 4.4. A hosted task keeps its page, its
            # prerequisites and its place in the workflow graph; what it loses
            # is a row of its own, because its settings are asked on a page
            # the user already has to visit.
            if task_id in HOSTED_TASKS:
                continue
            # Plan 32 §4.2/§4.3. A substep is settled by the row above it and
            # has no row of its own; the descriptor's own `order` still
            # decides the sequence of the rows that remain, so the number
            # below is a rank over the survivors rather than a second
            # hand-kept list to fall out of step with the first.
            if task_id in substeps:
                continue
            title = task.get('title') or task_id
            label = f'{number}. {title}'
            number += 1
            state = TaskState.READY
            if graph is not None:
                try:
                    state = graph.state(task_id)
                except Exception:
                    state = TaskState.READY
            row_state = TASK_ROW_STATE.get(state, WorkflowRowState.AVAILABLE)
            # Plan 32 §5.4. `WorkflowRowState.OPTIONAL` has had its own mark
            # since R166 and nothing emitted it, so five of the nine Gmsh rows
            # drew the same hollow circle as `4. Global sizing` and read as
            # work the user had to do. Only while the row is unsettled: once
            # something has happened to it -- run, skipped, configured, locked
            # behind a prerequisite -- that is what the row says, because what
            # happened outranks what was once allowed not to happen.
            if (row_state is WorkflowRowState.AVAILABLE
                    and task.get('optional')):
                row_state = WorkflowRowState.OPTIONAL
            # Plan 32 §4.2/§4.3. A row is the set of tasks one press settles,
            # so the row carries the worst news any of them has. This was
            # painted from the row task alone, and the substeps were folded
            # away in W1, so a failure inside a press had nowhere left to
            # show: MEASURED with the row task passed and one substep failed,
            # `5. Quality`, `8. Snap` and `Generate mesh` all painted the
            # green completed mark over a press that did not finish, on both
            # engines.
            #
            # DP-272. Only FAILED was folded, and a member has no row of its
            # own, so a member left STALE by an upstream change or left
            # WARNING by its own run was a state the reader never saw at
            # all: MEASURED on the same three rows of both engines, six
            # states for six, the row went on painting `completed`. The
            # worst news is now read by rank rather than by one name, and
            # only the paint moves -- the member keeps its own state in the
            # graph, which is where the evidence for it lives.
            # Plan 50 IP25 (DP-6382). A row is done only when every task its
            # press settles is: with Surface features, Castellation and Snap
            # on one row, a finished feature extraction under a castellation
            # that has not run painted the whole row ticked. The row reads
            # configured (or running) until its last required task finishes;
            # an optional member nobody used does not hold it back (DP-5744).
            if graph is not None and state in self.FINISHED_STATES:
                waiting = self._unfinishedMember(engine_id, task_id, graph)
                if waiting is TaskState.RUNNING:
                    row_state = WorkflowRowState.RUNNING
                elif waiting is not None:
                    row_state = WorkflowRowState.CONFIGURED
            if graph is not None and row_state is not WorkflowRowState.LOCKED:
                rank = ROW_STATE_FOLD_RANK.get(row_state, 0)
                for member in row_tasks(engine_id, task_id)[1:]:
                    try:
                        member_state = graph.state(member)
                    except Exception:                        # noqa: BLE001
                        continue
                    if (member_state not in FOLDED_MEMBER_STATES
                            or member_state is TaskState.STALE
                            and self._holdsNothingBack(member, graph)):
                        continue
                    folded = TASK_ROW_STATE[member_state]
                    if ROW_STATE_FOLD_RANK[folded] > rank:
                        row_state = folded
                        rank = ROW_STATE_FOLD_RANK[folded]
            enabled = state is not TaskState.LOCKED
            unchecked = getattr(self._branch, 'opensUnchecked', None)
            if callable(unchecked) and unchecked(task_id):       # DP-7997
                enabled = True
                row_state = WorkflowRowState.AVAILABLE
            # DP-6664. The run is on this row's stage: it opens, and says
            # running, though the record settles it only when the run ends.
            running = getattr(self._branch, 'isRunningRow', None)
            if callable(running) and running(task_id):
                enabled = True
                row_state = WorkflowRowState.RUNNING
            # Plan 40 UXA5 (F8e). The row repeats the cell count of the step
            # it stands for and carries the strip in its tooltip.
            strip = self._branch.resultStrip(task_id)
            if strip is not None:
                from foammesh.core.mesh.stage_strip import short_cells
                strip = dict(strip, short_cells=short_cells(strip['cells']))
            if (row_state is WorkflowRowState.CONFIGURED
                    and state in self.FINISHED_STATES
                    and self._onlyItsCheckIsLeft(engine_id, task_id, graph)):
                strip = dict(strip or {}, meaning=self.CHECK_LEFT)
            entries.append((
                label, TASK_TOKEN_PREFIX + task_id, enabled,
                row_state.value, strip))
        self._navigation.setBranchChildren(METHOD_TOKEN, entries)
        self._restoreBranchHighlight()
        synced = getattr(self, 'rowsSynced', None)
        if synced is not None:
            synced.emit()

    def _syncConditionalRows(self, engine_id: str) -> None:
        """Plan 54 W3 (Q9). Hide a conditional row the model does not need.

        Periodic is a row only while the case holds a periodic pair (one made
        on Geometry, or a Gmsh-only pair of the Periodic step itself). The
        row the reader is standing on is never taken away under them, and a
        case that cannot be read keeps every row.
        """
        conditional = CONDITIONAL_ROWS.get(engine_id) or {}
        if not conditional:
            return
        from foammesh.view.gmsh_workflow.periodic_page import (
            periodic_step_needed)
        try:
            client = getattr(self._branch, '_client', None)
            needed = periodic_step_needed(client.configuration())
        except Exception:                                    # noqa: BLE001
            needed = True
        current = ''
        try:
            current = str(self._branch.currentTask() or '')
        except Exception:                                    # noqa: BLE001
            pass
        on_screen = self._currentToken == TASK_TOKEN_PREFIX + current
        for task_id in conditional:
            # Only `gmsh.periodic` is conditional today; the rule is its.
            hidden = not needed and not (on_screen and current == task_id)
            set_row_hidden(engine_id, task_id, hidden)

    def refreshConditionalRows(self) -> None:
        """Read the conditional rows again (a pair was added or removed)."""
        if self._branch is not None:
            self._syncChildren()

    def _restoreBranchHighlight(self) -> None:
        """Put the outline's highlight back on the page that is on screen.

        DP-138. `setBranchChildren` replaces every child row, which throws
        away Qt's current index, and Qt falls back to the parent -- the
        section header. That rebuild runs on `taskChanged`, which is to say
        every time the page inside this branch changes, so walking to the
        next task or letting "Run to end" carry the branch through to Export
        left the outline highlighting `2. Mesh setup` over a page titled
        `Export`. MEASURED on the `45db9031` sweep: both the snappy
        `two_solid_block` layers frame and the `perforated_plate`
        castellation frame show exactly that.

        Only when the branch is the widget on screen. A field page -- Domain
        / Regions, Reference / Readiness -- owns the highlight while it is
        showing, and re-selecting a task under it would take the highlight
        off the page the user is on to fix the case where it was already
        off it.
        """
        currentWidget = getattr(self._ui.content, 'currentWidget', None)
        if not callable(currentWidget) or currentWidget() is not self._branch:
            return
        task_id = self._branch.currentTask()
        if task_id:
            self._navigation.setBranchCurrent(TASK_TOKEN_PREFIX + task_id)

    # -- Plan 37 UF5: unlock and undo from the outline --------------------- #

    UNLOCK_ACTION = 'Unlock and discard later results\u2026'
    UNDO_ACTION = 'Restore previous mesh and settings\u2026'

    def unlockTarget(self, token: str) -> str | None:
        """The locked task a row's unlock would reopen, or ``None``.

        The row's own task when it is locked; otherwise the first locked
        substep the row's press settles (a row carries its substeps).
        """
        token = self.resolveToken(token)
        if (self._branch is None or token is None
                or not str(token).startswith(TASK_TOKEN_PREFIX)):
            return None
        task_id = token[len(TASK_TOKEN_PREFIX):]
        engine_id = str(getattr(self._branch, 'engine_id', '') or '')
        for member in row_tasks(engine_id, task_id):
            if self._branch.resultLocked(member):
                return member
        return None

    def rowActions(self, token: str) -> list:
        """``(object name, label, enabled, tooltip, callback)`` per action."""
        token = self.resolveToken(token)
        if self._branch is None:
            return []
        undo = self._branch.undoAvailable()
        restore = (
            'outlineUndoUnlock', self.tr(self.UNDO_ACTION), bool(undo),
            '' if undo else self.tr('There is no unlock to undo.'),
            self._branch.requestUndoUnlock if undo else None)
        if token is None or not str(token).startswith(TASK_TOKEN_PREFIX):
            # DP-8260. A step before the mesher's own (1. Geometry): its
            # unlock says that a right click on a step takes it back.
            # DP-9341. The same menu as on every other step.
            return [('outlineUnlockStep', self.tr(self.UNLOCK_ACTION), False,
                     self.tr('A locked step here is unlocked by its padlock.'),
                     None), restore]
        target = self.unlockTarget(token)
        actions = [(
            'outlineUnlockStep', self.tr(self.UNLOCK_ACTION), target is not None,
            '' if target else self.lockRefusal(token) or self.tr(
                'This step is not locked: its settings can be changed as '
                'they are.'),
            (lambda: self._branch.requestUnlock(target)) if target else None)]
        actions.append(restore)
        return actions

    def _onOutlineMenu(self, position, token=None, global_position=None):
        """The row menu of the outline tree, or of the step ribbon.

        The ribbon names the step by its token and the screen position it was
        right-clicked at; the tree names a position in its own viewport.
        """
        tree = getattr(self._navigation, '_tree', None)
        parent = tree
        if token is None:
            if tree is None:
                return None
            index = tree.indexAt(position)
            if not index.isValid():
                return None
            token = str(index.data(TOKEN_ROLE) or '')
            global_position = tree.viewport().mapToGlobal(position)
        else:
            parent = getattr(self._ui, 'centralwidget', None) or tree
        actions = self.rowActions(token)
        if not actions:
            return None
        menu = QMenu(parent)
        menu.setObjectName('outlineRowMenu')
        for name, label, enabled, tooltip, callback in actions:
            action = menu.addAction(label)
            action.setObjectName(name)
            action.setEnabled(bool(enabled))
            action.setToolTip(tooltip)
            if callback is not None:
                action.triggered.connect(lambda _checked=False, cb=callback: cb())
        menu.setToolTipsVisible(True)
        popupMenu(menu, global_position)  # Plan 50 IP19: no nested loop
        return menu

    def _onRibbonMenu(self, token, global_position) -> None:
        self._onOutlineMenu(None, str(token or ''), global_position)

    # -- routing ----------------------------------------------------------- #

    def fieldPageToken(self, _widget) -> str | None:
        """Always ``None``: this branch hosts no field page of its own.

        DP-227 added this so the wizard could recognise the two field-group
        pages installed above Geometry by identity rather than by token. Plan
        32 W1 folded both into the Mesh setup page, which the wizard already
        recognises by identity, so there is nothing left for this to answer.
        The method stays because the wizard asks for it by name, and a missing
        attribute there would read as a page the wizard cannot place.
        """
        return None

    def _onBranchRequested(self, token: str) -> None:
        # Plan 32 §7.2. One door. An outline click and a `restoreRouteMemo`
        # both end up in `route`, so the lock is asked once and answers both.
        self.route(token)

    # -- the lock ---------------------------------------------------------- #

    def isLocked(self, token: str) -> bool:
        """Whether the workflow has not reached the row ``token`` names.

        Plan 32 §7.1. The lock is the task graph's own `LOCKED`, read live.
        This branch keeps no second frontier of its own: a row is shut when
        the prerequisites of its task are unmet and open the moment they are
        met, which is the same fact the outline paints and the same fact the
        facade refuses on. Anything that is not an engine task row -- Mesh
        setup, a legacy alias, a token this branch does not serve -- is not
        locked, because nothing in the workflow holds it.
        """
        token = self.resolveToken(token)
        if token is None or not str(token).startswith(TASK_TOKEN_PREFIX):
            return False
        if self._branch is None:
            return False
        try:
            return bool(self._branch.taskIsLocked(
                token[len(TASK_TOKEN_PREFIX):]))
        except Exception:                                    # noqa: BLE001
            return False

    def lockRefusal(self, token: str) -> str:
        """Why the row ``token`` names will not open, or ``''`` if it will.

        Named, not numbered. A refusal that says "step 9 is locked" tells the
        reader what they already pressed; what they need is the row that is
        in the way, by the title the outline shows for it.
        """
        token = self.resolveToken(token)
        if token is None or not str(token).startswith(TASK_TOKEN_PREFIX):
            return ''
        if self._branch is None:
            return ''
        try:
            return str(self._branch.lockRefusal(
                token[len(TASK_TOKEN_PREFIX):]))
        except Exception:                                    # noqa: BLE001
            return ''

    def _reportLocked(self, token: str) -> None:
        """Say why the press did nothing, in the place the shell says things.

        The status bar and not a dialog. A modal box is the right weight for
        a refusal the user asked for -- pressing Proceed on a blocked task --
        and the wrong weight for a click on a row that is drawn grey, which
        they may well have made by accident on the way somewhere else.
        """
        message = self.lockRefusal(token)
        if not message:
            return
        statusbar = getattr(self._ui, 'statusbar', None)
        if statusbar is not None:
            statusbar.showMessage(message, 8000)

    def _rowFor(self, token: str):
        """The outline row carrying ``token`` under a branch node, or None."""
        navigation = getattr(self, '_navigation', None)
        for parent in getattr(navigation, '_branchNodes', {}).values():
            for row in range(parent.rowCount()):
                child = parent.child(row)
                if child is not None and child.data(TOKEN_ROLE) == token:
                    return child
        return None

    def _rowIsShut(self, token: str) -> bool:
        """DP-1879. Whether the outline draws the row ``token`` disabled.

        A token with no row (a route a reopen restores before the engine has
        published its rows, a legacy alias) is not shut here: the lock above
        is the whole answer for it.
        """
        row = self._rowFor(token)
        return row is not None and not row.isEnabled()

    def _reportShutRow(self, token: str) -> None:
        """Say why a press on a row drawn locked did nothing."""
        message = self.lockRefusal(token)
        if not message:
            row = self._rowFor(token)
            label = str(row.data(BASE_LABEL_ROLE) or row.text()) if row is not None else ''
            message = self.tr(
                '{0} cannot be opened yet: complete the steps before it '
                'first.').format(label or self.tr('This step'))
        statusbar = getattr(self._ui, 'statusbar', None)
        if statusbar is not None:
            statusbar.showMessage(message, 8000)

    def frontierToken(self) -> str:
        """The furthest row the case may currently open.

        Plan 32 §4.2 item 4 (DP-237). Read off the rows every time it is
        asked, so that going back cannot retreat it: where the reader is
        standing is not part of the answer. When no engine row is open yet --
        a fresh Gmsh case, whose only runnable task is hosted on the shared
        Preparation row -- the frontier is the Mesh setup node above them.
        """
        node = self._navigation.branchNode(METHOD_TOKEN)
        frontier = METHOD_TOKEN
        if node is None:
            return frontier
        for row in range(node.rowCount()):
            token = str(node.child(row).data(TOKEN_ROLE) or '')
            if token and not self.isLocked(token):
                frontier = token
        return frontier

    #: DP-5711. The task states a reopened case counts as finished work.
    FINISHED_STATES = frozenset({
        TaskState.PASSED, TaskState.WARNING, TaskState.COMPLETED,
        TaskState.WAIVED, TaskState.SKIPPED})

    def _optionalTasks(self) -> frozenset:
        """The task ids the workflow lets a run leave out."""
        tasks = getattr(self._branch, 'workflow_tasks', ()) or ()
        return frozenset(
            str(task.get('task_id') or '') for task in tasks
            if task.get('optional')
            or str(task.get('cardinality') or '').endswith('optional'))

    def _holdsNothingBack(self, task_id: str, graph) -> bool:
        """`holds_nothing_back`, asked of the graph the outline paints."""
        info = next((task for task in self._branch.workflow_tasks
                     if task.get('task_id') == task_id), {})
        return holds_nothing_back(task_id, info, graph.state(task_id))

    def _unfinishedMember(self, engine_id: str, task_id: str, graph):
        """The state of the first required member of ``task_id``'s row that
        has not finished, or ``None`` when every one has.

        Plan 50 IP25 (DP-6382). A member that failed, went stale or warned is
        not "unfinished" here: that news is the fold's, and it outranks this.
        An optional member is skipped (DP-5744).
        """
        optional = self._optionalTasks()
        for member in row_tasks(engine_id, task_id)[1:]:
            if member in optional:
                continue
            try:
                member_state = graph.state(member)
            except Exception:                                # noqa: BLE001
                continue
            if (member_state in self.FINISHED_STATES
                    or member_state in FOLDED_MEMBER_STATES):
                continue
            return member_state
        return None

    #: DP-8992. With the mesh of the step there, after an undo of Layers, the
    #: row said "set up but not run yet".
    CHECK_LEFT = 'its mesh is made, and the check of it is still to be run'

    def _onlyItsCheckIsLeft(self, engine_id, task_id, graph) -> bool:
        """Whether every step of the row has run and only a check is open."""
        from foammesh.core.facade.domain_operations import (
            CHECK_TASK_OPERATIONS)

        optional = self._optionalTasks()
        return all(member in optional or member in CHECK_TASK_OPERATIONS
                   or graph.state(member) in self.FINISHED_STATES
                   for member in row_tasks(engine_id, task_id))

    def _rowFinished(self, token: str) -> bool:
        """Whether the row ``token`` is finished, read as the outline paints it.

        DP-5744. The row's own task is finished, and no task its press also
        settles failed or went stale (the member news the outline folds into
        the row). A member left ready -- an optional size field nobody added
        -- does not hold the row back: DP-5711 asked every member, and a
        ticked Sizing row with untouched optional members reopened the case
        on Preparation.

        Plan 50 IP25 (DP-6382). And every required member is finished too: a
        Refinement row whose features are extracted and whose castellation
        never ran is not done, so a reopened case continues on it.
        """
        graph = getattr(self._branch, 'graph', None)
        if graph is None or not token.startswith(TASK_TOKEN_PREFIX):
            return False
        task_id = token[len(TASK_TOKEN_PREFIX):]
        engine_id = str(getattr(self._branch, 'engine_id', '') or '')
        members = row_tasks(engine_id, task_id) or (task_id,)
        try:
            if graph.state(task_id) not in self.FINISHED_STATES:
                return False
            if any(graph.state(member) in (TaskState.FAILED, TaskState.STALE)
                   and not self._holdsNothingBack(member, graph)
                   for member in members if member != task_id):
                return False
            return self._unfinishedMember(engine_id, task_id, graph) is None
        except Exception:                                    # noqa: BLE001
            return False

    def anyRowFinished(self) -> bool:
        """DP-7850. Whether a task row of the outline is finished."""
        node = self._navigation.branchNode(METHOD_TOKEN)
        return node is not None and any(
            self._rowFinished(str(node.child(row).data(TOKEN_ROLE) or ''))
            for row in range(node.rowCount()))

    def resumeToken(self) -> str | None:
        """Where a reopened case continues (DP-5711), or None.

        The row after the last finished task row, when that row can be
        opened; the last finished row itself when nothing after it can. None
        when no task row is finished, so a case with no finished work opens
        as it always did.
        """
        node = self._navigation.branchNode(METHOD_TOKEN)
        if node is None or self._branch is None:
            return None
        tokens = [str(node.child(row).data(TOKEN_ROLE) or '')
                  for row in range(node.rowCount())]
        tokens = [token for token in tokens
                  if token.startswith(TASK_TOKEN_PREFIX)]
        finished = [index for index, token in enumerate(tokens)
                    if self._rowFinished(token)]
        if not finished:
            return None
        last = finished[-1]
        for token in tokens[last + 1:]:
            if not self.isLocked(token) and not self._rowIsShut(token):
                return token
        return tokens[last]

    def setLockBypass(self, flag: bool) -> None:
        """Open every row regardless of the workflow. Harnesses only.

        Plan 32 §7.3. `scripts/run_dual_pipeline_strict_gui.py` and
        `scripts/run_workflow_ux_audit.py` exist to walk every page of a
        fresh case; a lock that stopped them would turn the two scripts that
        measure this product into two scripts that measure row 4. Both arm
        this around one act and put it back in a `finally`.
        """
        self.lockBypass = bool(flag)
        if self._branch is not None:
            self._branch.lockBypass = self.lockBypass

    def route(self, token: str) -> bool:
        """Stand on a branch task, as clicking its outline row would.

        R168 wants this from outside the outline: reopening a case the user
        just named has to put them back on the task they were on, and going
        through the same door the outline uses is what keeps the token, the
        highlight and the page in step with each other.

        Plan 32 W1. The legacy aliases are resolved here, at the one door
        both `restoreRouteMemo` and an outline click come through, so a case
        saved on a row this release deleted opens on the page that replaced
        it rather than on nothing at all.

        Plan 32 §4.4/§5.1 (DP-236). And here is where the lock is enforced.
        The outline has drawn locked rows grey since R10 and the workflow
        graph has always known which rows they are, but the only question
        this method asked was whether a widget existed for the token -- and
        one exists for every task the engine publishes a page for. MEASURED
        on a fresh case: seven of snappy's eight engine rows and all nine of
        Gmsh's opened. A drawn lock that opens when pressed is not a lock.
        """
        token = self.resolveToken(token)
        if token is None:
            return False
        if token == METHOD_TOKEN:
            # Plan 54 R5. Mesh setup is no longer a step; the band's token
            # (a saved routeMemo, an old harness) opens the first open row.
            if not self.isLoaded() and not self.load():
                return False
            token = self.firstAvailableTaskToken()
            if not token:
                return False
        if self.isLocked(token) and not self.lockBypass:
            self._reportLocked(token)
            return False
        # DP-1879. And the row must be open in the outline too. The task
        # graph and the outline's painting of it are refreshed at different
        # moments, and in between the graph can call a row open that the
        # outline still draws locked. Routing then showed the task's page
        # while `setBranchCurrent` -- Qt drops a current index on a disabled
        # row in silence -- left the highlight, and the title, on the band
        # header: a Quality page under "3. Mesh setup". A page is opened
        # only when its row can stand with it.
        if not self.lockBypass and self._rowIsShut(token):
            self._reportShutRow(token)
            return False
        widget = self.widgetForToken(token)
        if widget is None:
            # The call above builds the pages the first time a case is
            # opened, so a row that was not yet knowable as locked when this
            # method started can be knowable now -- and `select` will have
            # refused it. A refusal with a reason, rather than a token that
            # looks to the caller like one nobody serves.
            if self.isLocked(token) and not self.lockBypass:
                self._reportLocked(token)
            return False
        self._currentToken = token
        self.pageRequested.emit(widget)
        return True

    @staticmethod
    def resolveToken(token):
        """The token that serves ``token`` now, or ``None`` for no route.

        Plan 32 W1. A token this branch never retired is returned unchanged,
        so the caller still refuses what it does not recognise; only a
        retired one is answered with ``None``.
        """
        if token in LEGACY_TOKEN_ALIASES:
            return LEGACY_TOKEN_ALIASES[token]
        return token

    def routeTokens(self) -> tuple[str, ...]:
        """Every token this branch can currently route to.

        Wider than `NavigationView.routeTokens`, deliberately: the outline
        answers which rows exist, and this answers what can be opened. A case
        saved on `preferences.execution` has to stay routable although no row
        carries that token any more, and `StepManager.restoreRouteMemo` asks
        this before it routes.
        """
        tokens = list(self._navigation.routeTokens())
        for legacy, target in LEGACY_TOKEN_ALIASES.items():
            if target is not None and legacy not in tokens:
                tokens.append(legacy)
        return tuple(tokens)

    def firstAvailableTaskToken(self) -> str | None:
        """The first task row of the band that is open.

        DP-271. The band is led by `3. Preparation`, which is a numbered
        stage of the shell and carries no task token, so the rows are told
        apart by their token and not by their position.
        """
        node = self._navigation.branchNode(METHOD_TOKEN)
        if node is None:
            return None
        for row in range(node.rowCount()):
            item = node.child(row)
            token = str(item.data(TOKEN_ROLE) or '')
            if item.isEnabled() and token.startswith(TASK_TOKEN_PREFIX):
                return token
        return None

    def nextAvailableTaskToken(self, current: str) -> str | None:
        """The next row after ``current`` that still wants something.

        A7 made this skip every row it found already accepted, so that
        settling a late task would not re-open an early one. Plan 32 §7.4
        (DP-237) takes that back out. On a first pass "the next row" and "the
        next unfinished row" are the same row, which is why the difference
        went unseen; they part the moment a reader goes back to check a
        number. MEASURED with rows 4 to 8 settled: Proceed from row 5 landed
        on row 9 -- `snappy.layers`, `gmsh.periodic` -- carrying the reader
        past four rows of their own work with nothing said. A finished row is
        a progress indicator, it re-opens read-write, and its Proceed moves
        exactly one row. Skipping ahead is what the lock refuses; the row
        under Proceed is never locked, because a locked row is disabled.

        When ``current`` is not a row of this branch at all -- a legacy step
        page carries a stale token -- the walk starts at the top rather than
        returning nothing. It stops at the end instead of wrapping.
        """
        node = self._navigation.branchNode(METHOD_TOKEN)
        if node is None:
            return None
        tokens = [str(node.child(row).data(TOKEN_ROLE) or '')
                  for row in range(node.rowCount())]
        try:
            start = tokens.index(current) + 1
        except ValueError:
            start = 0
        for row in range(start, node.rowCount()):
            item = node.child(row)
            if not item.isEnabled():
                continue
            # DP-271. The band is led by `3. Preparation`, a numbered stage
            # of the shell rather than a task this engine published, and it
            # carries no task token. It is a row of the walk but it is not
            # the answer to *this* question, which is which task row comes
            # next; answering with its empty token read as "no next task".
            if not tokens[row].startswith(TASK_TOKEN_PREFIX):
                continue
            return tokens[row]
        return None

    def firstBlockedTask(self) -> tuple[str, str] | None:
        """The first row the branch will not let the user open.

        A8. Proceed used to do nothing at all when the next task was locked --
        no dialog, no status line, no outline change -- so a blocked button and
        a broken button looked identical. The caller uses this to say which row
        is in the way, and to offer to open it.

        Plan 32 §7.1. The question is asked of `isLocked` and of nothing else.
        This used to read `item.isEnabled()`, which is a *painting* of the
        lock written by `_syncChildren`, so the two answered the same question
        from two sources and agreed only while the painting was fresh.
        MEASURED on the unfixed tree, both engines, with the first row settled
        and no repaint yet -- the state the press is in when `_reportNoNextTask`
        is reached -- this named `5. Base grid` and `4. Global sizing`, rows
        the lock had already opened, under a dialog that says they are locked
        and offers to open them. The label still comes off the outline,
        because the label is what the reader saw.
        """
        node = self._navigation.branchNode(METHOD_TOKEN)
        if node is None:
            return None
        for row in range(node.rowCount()):
            item = node.child(row)
            token = str(item.data(TOKEN_ROLE) or '')
            if self.isLocked(token):
                return (token,
                        str(item.data(BASE_LABEL_ROLE) or item.text()))
        return None

    def taskTitles(self) -> dict:
        """Task id to the title the outline shows for it."""
        if self._branch is None:
            return {}
        titles = {}
        for task in self._branch.workflow_tasks:
            task_id = task.get('task_id')
            if task_id:
                titles[task_id] = task.get('title') or task_id
        return titles

    def widgetForToken(self, token: str):
        """Resolve a navigation token to the content widget that serves it."""
        if not self.isLoaded() and not self.load():
            return None
        token = self.resolveToken(token)
        if token is None:
            return None
        if token == METHOD_TOKEN:
            # Plan 54 R5. The band is not a page: it opens its first open row.
            token = self.firstAvailableTaskToken()
            if not token:
                return None
        if token.startswith(TASK_TOKEN_PREFIX):
            task_id = token[len(TASK_TOKEN_PREFIX):]
            if self._branch.select(task_id):
                self._navigation.setBranchCurrent(token)
                return self._branch
        return None
