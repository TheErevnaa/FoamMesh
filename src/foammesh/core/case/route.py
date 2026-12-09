"""Plan 54 R1: the target and the mesher a case is created with.

A case gets its target (OpenFOAM or SU2) and its mesher (snappyHexMesh or
Gmsh) when it is made, in the write that makes it, so that a case made by a
door of the window or by the local API is never without them (Plan 54
section 4.1, Q2).

This module is the one place the pair is decided and written at creation:

* :func:`resolve` turns what a caller gave (either, both or neither) into an
  allowed pair, or refuses with the reason;
* :func:`stage` writes the pair into a configuration that its caller saves or
  commits;
* :func:`of_case` reads the pair of a case folder without opening the case
  (the version list of ``window.project``);
* :func:`foamcad_proposal` is the pair proposed for a FoamCAD model;
* :func:`probe_mesher` is the status line of one mesher on the start sheet.

No Qt here. The code words stay ``engine_id`` and ``target_solver`` (R0
decision 14); only the window says "mesher".
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from foammesh.db.configurations_schema import MeshEngine, TargetSolver

#: In the order the sheet offers them.
TARGETS = (TargetSolver.OPENFOAM.value, TargetSolver.SU2.value)
MESHERS = (MeshEngine.SNAPPY.value, MeshEngine.GMSH.value)

UNSELECTED = MeshEngine.UNSELECTED.value


@dataclass(frozen=True)
class Route:
    """The mesher and the target of a case."""
    engine_id: str
    target_solver: str

    def to_dict(self) -> dict:
        return {'engine_id': self.engine_id,
                'target_solver': self.target_solver}


#: Plan 54 section 4.1: OpenFOAM + snappyHexMesh on first run.
FIRST_RUN = Route(MeshEngine.SNAPPY.value, TargetSolver.OPENFOAM.value)


def _token(value) -> str:
    return str(getattr(value, 'value', value) or '').strip().lower()


def refusal(engine_id, target_solver) -> str:
    """Why *engine_id* cannot mesh for *target_solver*, or ``''``."""
    from foammesh.core.engine.registry import engine_incompatibility
    return engine_incompatibility(_token(engine_id), _token(target_solver))


def allowed_meshers(target_solver) -> tuple[str, ...]:
    """The meshers *target_solver* allows, in the sheet's order."""
    return tuple(item for item in MESHERS
                 if not refusal(item, target_solver))


def _known(last) -> Route | None:
    """*last* as a :class:`Route` when it is an allowed pair, else None."""
    if isinstance(last, Route):
        engine, target = last.engine_id, last.target_solver
    elif isinstance(last, dict):
        engine = _token(last.get('engine_id'))
        target = _token(last.get('target_solver'))
    else:
        return None
    if engine not in MESHERS or target not in TARGETS:
        return None
    if refusal(engine, target):
        return None
    return Route(engine, target)


def resolve(engine_id=None, target_solver=None, *, last=None) -> Route:
    """The pair a new case is made with.

    What is left out is the default of Plan 54 section 4.1: the pair last
    used (*last*, from the app settings) and OpenFOAM + snappyHexMesh when
    there is none. A target given alone keeps the default mesher when the
    target allows it and takes the first mesher it allows otherwise (SU2
    gives Gmsh). A mesher given alone keeps the default target when that
    target allows the mesher, else OpenFOAM.

    Raises :class:`ValueError` for an unknown id, for ``unselected``, and for
    a pair given in full that cannot work (SU2 + snappyHexMesh), with the
    reason.
    """
    default = _known(last) or FIRST_RUN
    engine = _token(engine_id)
    target = _token(target_solver)
    if engine and engine not in MESHERS:
        raise ValueError(
            'engine_id must be one of: ' + ', '.join(MESHERS))
    if target and target not in TARGETS:
        raise ValueError(
            'target_solver must be one of: ' + ', '.join(TARGETS))
    if engine and target:
        reason = refusal(engine, target)
        if reason:
            raise ValueError(reason)
        return Route(engine, target)
    if target:
        allowed = allowed_meshers(target)
        return Route(default.engine_id if default.engine_id in allowed
                     else allowed[0], target)
    if engine:
        if not refusal(engine, default.target_solver):
            return Route(engine, default.target_solver)
        return Route(engine, TargetSolver.OPENFOAM.value)
    return default


def stage(data, route: Route) -> bool:
    """Write *route* into *data*, a configuration its caller saves or commits.

    Both keys go into the one write. Returns whether either changed.
    """
    from foammesh.core.engine.registry import (
        configured_engine_id, configured_target_solver)
    changed = False
    if configured_target_solver(data) != route.target_solver:
        data.setValue('mesh/targetSolver', TargetSolver(route.target_solver))
        changed = True
    if configured_engine_id(data) != route.engine_id:
        data.setValue('mesh/engine', MeshEngine(route.engine_id))
        changed = True
    return changed


def write_new(db, route: Route) -> bool:
    """Write *route* into *db*, the configuration of a case being made, and
    save it. For the function that creates the case only: an open case is
    changed through its project state (a recorded transaction), not here.
    Returns whether either value changed.
    """
    data = db.checkout()
    if not stage(data, route):
        return False
    db.commit(data)
    db.save()
    return True


def of_configuration(db) -> dict:
    """``{engine_id, target_solver}`` of an open configuration."""
    from foammesh.core.engine.registry import (
        configured_engine_id, configured_target_solver)
    return {'engine_id': configured_engine_id(db),
            'target_solver': configured_target_solver(db)}


_MESH_BLOCK = re.compile(r'^mesh:[ \t]*\r?\n((?:[ \t]+.*\r?\n?|[ \t]*\r?\n)*)',
                         re.MULTILINE)


def _leaf(block: str, key: str) -> str | None:
    """The value of the direct child *key* of the ``mesh:`` block."""
    indent = None
    for line in block.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        depth = len(line) - len(line.lstrip())
        if indent is None:
            indent = depth
        if depth != indent:
            continue
        name, colon, value = stripped.partition(':')
        if colon and name.strip() == key:
            return value.strip().strip('\'"')
    return None


def of_case(case: str | Path) -> dict:
    """``{engine_id, target_solver}`` of the case folder *case*.

    Read from the case's saved configuration without opening the case: only
    the settings text is read, not the geometry held beside it, and only its
    ``mesh`` block is looked at. Each value is ``None`` when the folder holds
    no configuration or it cannot be read.
    """
    answer = {'engine_id': None, 'target_solver': None}
    case = Path(case)
    from foammesh.db.configurations import FILE_NAME
    for folder in (case / 'foammesh', case):
        path = folder / FILE_NAME
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        return _of_configurations_file(path)
    return answer


def of_configuration_bytes(data: bytes) -> dict:
    """``{engine_id, target_solver}`` from the bytes of a saved
    ``configurations.h5`` (a version file's state part, Plan 54 Addendum A,
    read without unpacking the file)."""
    import io
    return _of_configurations_file(io.BytesIO(bytes(data)))


def _of_configurations_file(source) -> dict:
    answer = {'engine_id': None, 'target_solver': None}
    try:
        from foammesh.db.file_db import CONFIGURATIONS_KEY, _h5py
        with _h5py().File(source, 'r') as file:
            text = file[CONFIGURATIONS_KEY][()]
    except Exception:  # noqa: BLE001 - a version list is not an open
        return answer
    if isinstance(text, bytes):
        text = text.decode('utf-8', 'replace')
    found = _MESH_BLOCK.search(str(text))
    if found is None:
        return answer
    block = found.group(1)
    engine = _token(_leaf(block, 'engine')) or UNSELECTED
    target = _token(_leaf(block, 'targetSolver')) or UNSELECTED
    answer['engine_id'] = (
        engine if engine in MESHERS else UNSELECTED)
    answer['target_solver'] = (
        target if target in TARGETS else UNSELECTED)
    return answer


def foamcad_proposal(handoff: dict, *, last=None) -> Route:
    """The pair proposed for the FoamCAD model of *handoff* (Plan 54 4.1).

    The mesher is the one the file was saved for: its ``mesh.engine`` when it
    names one, else the one its geometry is for; a file with geometry for
    both gives the mesher last used, else Gmsh (as the load chose before).
    The target is the file's ``mesh.target_solver`` when it names one, else
    the target last used when it allows that mesher, else OpenFOAM.
    """
    handoff = handoff if isinstance(handoff, dict) else {}
    mesh = handoff.get('mesh') if isinstance(handoff.get('mesh'), dict) else {}
    default = _known(last)
    engine = _token(mesh.get('engine') or mesh.get('engine_id'))
    if engine not in MESHERS:
        roles = {_token(row.get('role')) for row in handoff.get('geometry')
                 or () if isinstance(row, dict)}
        carried = [item for item in MESHERS if item in roles]
        if len(carried) == 1:
            engine = carried[0]
        elif default is not None and (not carried
                                      or default.engine_id in carried):
            engine = default.engine_id
        else:
            engine = MeshEngine.GMSH.value
    target = _token(mesh.get('target_solver') or mesh.get('targetSolver'))
    if target not in TARGETS or refusal(engine, target):
        target = (default.target_solver
                  if default is not None
                  and not refusal(engine, default.target_solver)
                  else TargetSolver.OPENFOAM.value)
    return Route(engine, target)


def foamcad_meshers(handoff: dict) -> tuple[str, ...]:
    """The meshers the FoamCAD model of *handoff* carries geometry for."""
    handoff = handoff if isinstance(handoff, dict) else {}
    roles = {_token(row.get('role')) for row in handoff.get('geometry') or ()
             if isinstance(row, dict)}
    return tuple(item for item in MESHERS if item in roles)


def probe_mesher(engine_id, target_solver, capabilities, *,
                 refresh: bool = False) -> dict:
    """Whether the runtime of *engine_id* is found, as the sheet says it.

    The same probe ``mesh.engine.probe`` runs (the engine's own, judged for
    *target_solver*); a sheet shown with no case open has no case to ask
    through. May take seconds (a cold WSL distro), so a caller in the window
    runs it on a worker thread. Answers ``{engine_id, available, reason,
    version, status}`` and never raises.
    """
    from foammesh.core.engine.registry import ENGINE_REGISTRY
    engine = _token(engine_id)
    try:
        if refresh:
            capabilities.refresh()
        report = ENGINE_REGISTRY.get(engine).probe(
            capabilities, refresh=refresh,
            target_solver=_token(target_solver)).to_dict()
    except Exception as error:  # noqa: BLE001 - a status line, not a gate
        return {'engine_id': engine, 'available': False,
                'reason': str(error) or type(error).__name__,
                'version': None, 'status': 'ready'}
    return {'engine_id': engine, 'available': bool(report.get('available')),
            'reason': str(report.get('reason') or ''),
            'version': report.get('version'), 'status': 'ready'}


def display_name(engine_id) -> str:
    """The mesher's name as the window writes it."""
    from foammesh.core.engine.registry import ENGINE_REGISTRY
    try:
        return ENGINE_REGISTRY.get(_token(engine_id)).descriptor.display_name
    except Exception:  # noqa: BLE001
        return str(engine_id)


def target_name(target_solver) -> str:
    from foammesh.core.engine.registry import solver_display_name
    return solver_display_name(_token(target_solver))
