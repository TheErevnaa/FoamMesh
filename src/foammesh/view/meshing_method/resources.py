"""Plan 54 W1: this machine's mode and cores (R0 decision 3, Q13 a).

The header's ``N cores`` control and the Mesh settings sheet set how much of
*this machine* a run may have. The values are the machine's, kept in the app
settings (``AppSettings.getMeshResources``), not the case's: a project opened
on a smaller machine is never asked for cores it does not have. The case's
own ``mesh/execution/mode`` and ``maxCpuCores`` are the first suggestion
before this machine has values of its own, and they are written from these
values when a run starts (:func:`write_to_case`), so the case records what
it ran with and a redistribute keeps working.

A change never stops, unlocks or discards anything: it applies to the next
run. Nothing here writes a file; the app settings store does, and the case
is written through the facade (AF8).
"""
from __future__ import annotations

from dataclasses import dataclass

MODES = ('auto', 'serial', 'parallel')
MODE_TITLES = {'auto': 'Auto', 'serial': 'Serial', 'parallel': 'Parallel'}
MODE_FIELD = 'mesh.execution.mode'
CORES_FIELD = 'mesh.execution.max_cpu_cores'


@dataclass(frozen=True)
class Resources:
    """``mode`` (auto, serial or parallel) and ``cores`` (0 = Auto's own)."""

    mode: str = 'auto'
    cores: int = 0

    def as_dict(self) -> dict:
        return {'mode': self.mode, 'cores': int(self.cores)}


def normal_mode(value) -> str:
    mode = str(getattr(value, 'value', value) or 'auto')
    mode = mode.rsplit('.', 1)[-1].lower()
    return mode if mode in MODES else 'auto'


def machine_cores() -> int:
    """The CPUs of the machine the mesher runs on, as last read.

    ``meshing_host`` never blocks: before the WSL host has answered it is
    this PC's own count.
    """
    try:
        from foammesh.core.execution.resources import meshing_host
        return max(1, int(meshing_host().logical_cores or 1))
    except Exception:                                        # noqa: BLE001
        import os
        return max(1, int(os.cpu_count() or 1))


def lowered(resources: Resources, available: int | None = None
            ) -> tuple[Resources, str]:
    """``(resources, note)``: cores above what the machine has are lowered.

    The note is the one status line that says so; '' when nothing changed.
    """
    available = int(available or machine_cores())
    if resources.cores > available:
        note = ('This machine has {0} cores: the core count was lowered '
                'from {1} to {0}.').format(available, resources.cores)
        return Resources(resources.mode, available), note
    return resources, ''


def case_suggestion(client) -> Resources:
    """The case's own mode and cores: the first suggestion on a machine
    that has none of its own yet."""
    try:
        values = client.field_values((MODE_FIELD, CORES_FIELD))
    except Exception:                                        # noqa: BLE001
        return Resources()
    try:
        cores = max(0, int(values.get(CORES_FIELD) or 0))
    except (TypeError, ValueError):
        cores = 0
    return Resources(normal_mode(values.get(MODE_FIELD)), cores)


def current(settings=None, client=None) -> Resources:
    """This machine's mode and cores, else the case's (Q13 a)."""
    if settings is None:
        from foammesh.app import app
        try:
            settings = app.settings
        except (AssertionError, AttributeError):
            # No app settings yet (early start-up, a bare page): the
            # case's values are the answer.
            settings = None
    held = None
    getter = getattr(settings, 'getMeshResources', None)
    if callable(getter):
        try:
            held = getter()
        except Exception:                                    # noqa: BLE001
            held = None
    if held:
        return Resources(normal_mode(held.get('mode')),
                         max(0, int(held.get('cores') or 0)))
    if client is not None:
        return case_suggestion(client)
    return Resources()


def store(resources: Resources, settings=None) -> bool:
    if settings is None:
        from foammesh.app import app
        try:
            settings = app.settings
        except (AssertionError, AttributeError):
            settings = None
    setter = getattr(settings, 'setMeshResources', None)
    if not callable(setter):
        return False
    return bool(setter(resources.mode, resources.cores))


def _auto(engine_id: str, of_case: bool = True):
    """Auto's count as a run of the open case gets it (DP-9604).

    The size of the mesh was left out: a small snappyHexMesh case read
    "15 cores" here and ran on two. *of_case* False: a case that is still to
    be made, whose size nothing tells.
    """
    from foammesh.core.execution.resources import auto_cpu_count
    engine = engine_id or 'snappy'
    cells = _expected_cells(engine) if of_case else None
    return (auto_cpu_count(engine, expected=cells) if cells
            else auto_cpu_count(engine))


def _expected_cells(engine_id: str) -> int | None:
    from foammesh.view.engine_context import WHEN_SNAPPY, engine_holds
    if not engine_holds(engine_id, *WHEN_SNAPPY):
        return None
    try:
        from foammesh.app import app
        from foammesh.core.facade.domain_operations import DomainOperations
        return DomainOperations._expected_snappy_cells(
            app.facadeClient.session())
    except Exception:                                        # noqa: BLE001
        return None                 # no case is open


def count(resources: Resources, engine_id: str = 'snappy', *,
          of_case: bool = True) -> int:
    """The ranks (snappyHexMesh) or threads (Gmsh) a run of these gets."""
    if resources.mode == 'serial':
        return 1
    if resources.cores > 0:
        return int(resources.cores)
    try:
        return int(_auto(engine_id, of_case).count)
    except Exception:                                        # noqa: BLE001
        return max(1, machine_cores() - 1)


def header_text(resources: Resources, engine_id: str = 'snappy', *,
                next_run: bool = False) -> str:
    """``2 cores`` (``1 core``); ``8 cores from the next run`` while a
    run is going and the value was changed under it."""
    number = count(resources, engine_id)
    text = '1 core' if number == 1 else f'{number} cores'
    if next_run:
        text += ' from the next run'
    return text


def tooltip(resources: Resources, engine_id: str = 'snappy', *,
            of_case: bool = True) -> str:
    """The header control's tooltip: how the count was reached."""
    number = count(resources, engine_id, of_case=of_case)
    unit = 'threads' if str(engine_id).startswith('gmsh') else 'ranks'
    if resources.mode == 'serial':
        head = 'Serial: one process.'
    elif resources.mode == 'auto':
        try:
            reason = _auto(engine_id, of_case).reason
        except Exception:                                    # noqa: BLE001
            reason = ''
        head = f'Auto: {number} cores… {reason}'.rstrip()
        if not head.endswith('.'):
            head += '.'
    else:
        head = f'Parallel: {number} {unit}.'
    return head + ' ' + KEPT_NOTE


#: What the count is not (2026-12-15: said on hover, not under the box).
KEPT_NOTE = ('Kept for this machine; a change applies to the next run and '
             'unlocks nothing.')


def basis_line(resources: Resources, engine_id: str = 'snappy', *,
               of_case: bool = True) -> str:
    """The line under the cores box: the count and how it was reached,
    without the note on what it is not (that is its tooltip)."""
    text = tooltip(resources, engine_id, of_case=of_case)
    return text[:-len(KEPT_NOTE)].rstrip() if text.endswith(KEPT_NOTE) else text


def case_patch(resources: Resources, client) -> dict:
    """The ``configuration.patch`` that records ``resources`` in the case;
    empty when the case already holds them."""
    held = case_suggestion(client)
    patch = {}
    if held.mode != resources.mode:
        patch[MODE_FIELD] = resources.mode
    if held.cores != resources.cores:
        patch[CORES_FIELD] = int(resources.cores)
    return patch


async def write_to_case(client, resources: Resources | None = None) -> str:
    """Decision 3: the machine's mode and cores go into the case when a run
    starts. '' when written (or nothing to write), else the reason."""
    if client is None:
        return ''
    resources = resources or current(client=client)
    resources, _note = lowered(resources)
    patch = case_patch(resources, client)
    if not patch:
        return ''
    write_down = getattr(client, 'write_down', None)
    if write_down is None:
        return ''
    try:
        await write_down(patch)
    except Exception as error:                               # noqa: BLE001
        return f'The cores for this run could not be recorded: {error}'
    return ''
