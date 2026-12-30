"""How much memory a worker may have, and who goes next (Plan 35 CR2/CR3).

A polyMesh parse used to run inside the GUI process. On a mesh a few million
cells large it took gigabytes, the machine paged, WSL stalled and the window
went with it. The parse now runs in a worker process (``foammesh.workers``),
and this module decides, *before* that worker is started, whether the machine
can afford it:

* **The budget** is the physical memory Windows says is available
  (``GlobalMemoryStatusEx``), minus a reserve kept for the GUI itself. The
  working set of the WSL VM (``vmmem`` / ``vmmemWSL``) is reported beside it
  but not subtracted: the pages the VM holds are in use, so "available"
  already leaves them out (DP-6401, Plan 50 IP21). A mesher, which runs
  *inside* the VM, is admitted on the VM's own figures instead
  (:func:`mesher_budget`, DP-6400).
* **The estimate** comes from the list counts in the polyMesh headers
  (:func:`foammesh.core.mesh.poly_mesh_boundary.read_counts`), times a factor
  per operation recorded next to :data:`PEAK_FACTORS`.
* **One heavy worker at a time**, with a queue. Checks after a run are queued
  rather than raced.
* **A hard cap per worker**: a Windows Job Object with
  ``JOB_OBJECT_LIMIT_PROCESS_MEMORY`` set to the grant, plus
  ``KILL_ON_JOB_CLOSE`` so a worker cannot outlive the GUI that started it. A
  wrong estimate therefore ends the *worker* -- reported ``over_budget``, not as
  a crash -- instead of paging the whole machine.

Numbers from Plan 35 §9 D12, to be re-set from the CR11 K5 measurements: a
1 GB GUI reserve; the preview capped at 2 M triangles / 256 MB. The full
volume and the section have no cell cap: only their memory estimate against
the free RAM decides.

Nothing here imports Qt or VTK; the worker imports it too.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
import dataclasses
from dataclasses import dataclass, field
import itertools
import logging
import os
import sys
import time

logger = logging.getLogger(__name__)

MIB = 1024 * 1024
GIB = 1024 * MIB

#: D12. Kept back for the GUI process whatever the workers are doing.
GUI_RESERVE_BYTES = 1 * GIB
#: D12. The boundary preview (CR3) is capped at this many triangles and bytes.
PREVIEW_MAX_TRIANGLES = 2_000_000
PREVIEW_MAX_BYTES = 256 * MIB
#: "Load full volume", the section worker and the topology read have no
#: fixed cell or byte cap (2026-10-01: a mesh may go beyond 150 M cells when
#: the RAM holds it). They are admitted on their estimated memory against
#: what the machine has free -- :func:`memory_refusal` says why when not.

#: What a worker costs before it reads anything: the interpreter, numpy and
#: the facade modules it imports. MEASURED at ~60 MB RSS for the imports on
#: this machine; the floor is generous because a cap below the import cost
#: fails every check for a reason that has nothing to do with the mesh.
WORKER_FLOOR_BYTES = 384 * MIB
#: The grant is the estimate times this, so an estimate that is a little low
#: does not end a worker that would have finished.
CAP_HEADROOM = 1.5

#: Test and support overrides. The budget one replaces the measured budget
#: (K5b "budget forced low"); the cap one replaces every worker's Job Object
#: limit (K5b "cap below the real need").
ENV_BUDGET = 'FOAMMESH_ADMISSION_BUDGET_BYTES'
ENV_WORKER_CAP = 'FOAMMESH_WORKER_MEMORY_CAP_BYTES'

#: Bytes of peak per unit of mesh, per operation. The parse is the peak: the
#: current reader (CR2b replaces it) tokenises each list into Python ``bytes``
#: objects before converting, which costs roughly 60 bytes per token on top of
#: the raw file and its comment-stripped copy. ``file`` multiplies the size on
#: disk of the lists the operation reads; the rest are per count.
PEAK_FACTORS: dict[str, dict[str, float]] = {
    # Boundary-only read: the faces file is scanned, only boundary faces are
    # tokenised, and points are converted in bounded chunks.
    'quality.fidelity': {'file': 1.2, 'boundary_faces': 400.0,
                         'points': 40.0, 'fixed': 64 * MIB},
    # The full volume, then a VTK polyhedron grid and a cell locator.
    'quality.resolution': {'file': 6.0, 'faces': 120.0, 'points': 48.0,
                           'cells': 900.0, 'fixed': 64 * MIB},
    # The full volume and a handful of per-cell float arrays. DP-1022, CR11
    # K5: on the 9.9 M-cell layered fixture (1.86 GB of ASCII polyMesh) the
    # worker peaked at 27.7 GB against 16.3 GB estimated (200 a cell), so a
    # granted run died at its 1.5x cap after 70 s instead of being refused up
    # front. 1750 a cell puts that mesh at 30.6 GB, 10% over the measurement.
    'quality.cell_fields': {'file': 6.0, 'faces': 120.0, 'points': 48.0,
                            'cells': 1750.0, 'fixed': 64 * MIB},
    # The full volume; beside it only the faces of the cells on the walls.
    'quality.layer_heights': {'file': 6.0, 'faces': 120.0, 'points': 48.0,
                              'fixed': 64 * MIB},
    # Composes reports already on disk; reads no mesh.
    'quality.summary': {'fixed': 16 * MIB},
    # CR3. The preview: the bounded boundary read, then VTK polydata, the
    # feature edges and the packed copy -- a few hundred bytes a boundary
    # face. Face zones are read in full (``read_face_zone_surfaces``), which
    # ``estimate_peak_bytes`` adds when the case has any. Unmeasured.
    'mesh.preview': {'file': 1.2, 'boundary_faces': 600.0, 'points': 40.0,
                     'fixed': 128 * MIB},
    # The preview of a case the bounded reader cannot read: the VTK reader
    # holds the whole mesh while it extracts the patches.
    'mesh.preview.vtk': {'file': 3.0, 'faces': 60.0, 'points': 48.0,
                         'fixed': 128 * MIB},
    # "Load full volume": the reader's volume, its exterior and the .vtu.
    # DP-1429: this row estimated 27.8 GB (6 file + 120 face + 48 point + 900
    # cell) for the 15 M-cell mesh whose worker peaked at 3.35 GB commit /
    # 2.9 GB working set, so the load was refused with 57-65 GB of RAM free.
    # Re-set from the worker body run alone under the worker's thread
    # settings (plans/evidence/plan39/closures/DP1429.md): the peak (commit)
    # is 1.14 GiB at 5 M cells, 3.27 GiB at 15 M (binary hex boxes), 0.96 GiB
    # at 3.4 M ASCII, and the estimate is 1.4-1.8x it on every measured box (2.2x on the
    # 120-150 k-cell snappy meshes, where a fixed baseline dominates).
    # Only this row changed: quality.* and mesh.preview.vtk keep their own.
    'mesh.volume': {'file': 1.0, 'faces': 30.0, 'points': 48.0,
                    'cells': 60.0, 'fixed': 64 * MIB},
    # Plan 37 UF10: an exact section in the worker (``worker_section``). It
    # reads the whole topology, never builds a VTK volume, and writes only
    # the polygons the planes meet. MEASURED (plans/evidence/plan37/
    # uf10-worker-section.md): peak working set 370-600 bytes a cell on the
    # 1 M / 8 M / 20 M-cell hex blocks, so the top of that range per cell.
    'mesh.section': {'cells': 600.0, 'fixed': 128 * MIB},
    # The same section coloured by a quality field (UF9). Over the whole
    # mesh the quality fields MEASURED 2,770-2,780 bytes a cell more than the
    # cut (1 M-cell hex block 0.33 -> 3.11 GB, 8 M 2.21 -> 24.35 GB). Since
    # 2026-10-01 the worker computes them for the drawn cells only
    # (``cell_fields.compute_cell_fields_for``): MEASURED on a 20 M-cell
    # block, clip, skewness: 5.09 -> 6.52 GB (293 k drawn cells). The 400
    # bytes a cell and 256 MiB over ``mesh.section`` are the margin the
    # worker holds the drawn cells' quality to (``worker_section._quality``;
    # the 256 MiB colours ~90 k drawn cells of any mesh); past it the colour
    # is unavailable with the RAM it needs, never a crash.
    'mesh.section.quality': {'cells': 1000.0, 'fixed': 384 * MIB},
}
#: Plan 35 CR7. OCCT and the export writers in a worker. A B-Rep read costs
#: far more than its file: MEASURED on `helical_pipe.step` (1.2 MB), a
#: default-deflection import peaked at 0.22 GiB and a 0.01 one at 1.25 GiB
#: (DP-508) -- the tessellation cap bounds the rest.
PEAK_FACTORS.update({
    'cad.import': {'file': 200.0, 'fixed': 768 * MIB},
    'cad.check': {'file': 100.0, 'fixed': 512 * MIB},
    'cad.move_solid': {'file': 200.0, 'fixed': 512 * MIB},
    'cad.repair_preview': {'file': 200.0, 'fixed': 768 * MIB},
    'cad.sheets_apart': {'file': 100.0, 'fixed': 256 * MIB},
    'cad.solids': {'file': 100.0, 'fixed': 256 * MIB},
    'cad.tessellate_file': {'file': 200.0, 'fixed': 768 * MIB},
    'export.dataset': {'fixed': 768 * MIB},
    # DP-7747. The VTU file: the whole mesh is in the worker, so it runs
    # under the free RAM, as when the window's own process wrote it.
    'export.vtk': {'fixed': 768 * MIB},
})
#: What a face-zone read costs, per face and point of the whole mesh.
FACE_ZONE_FACTORS = {'faces': 120.0, 'points': 48.0}
#: Operations that hold the single heavy slot.
HEAVY_OPERATIONS = frozenset({
    'quality.fidelity', 'quality.resolution', 'quality.cell_fields',
    'quality.layer_heights', 'mesh.preview', 'mesh.volume', 'mesh.section',
})
#: DP-5714 / DP-5715. Operations whose worker runs under the free RAM
#: (:attr:`MemorySnapshot.budget`: available - GUI reserve, DP-6401), not under
#: 1.5x its estimate. "Load full volume" on a 2.12 M-cell snappy mesh was
#: granted 1.7 GB (1.5x a ~1.1 GB estimate) and stopped there, whatever RAM
#: was free: the rows are calibrated on hex boxes and a large polyhedral mesh
#: was never measured (DP-1429). User rule 2026-10-23 (DP-5715): no per-job cap
#: may stop a display worker short of what the machine has free, and the
#: memory notice comes up only when the need exceeds what is free. So every
#: heavy worker -- the preview, the volume, the section (and its quality
#: colour) and the quality checks, which read the same mesh -- runs under the
#: free RAM; the estimate still admits or refuses it up front. The CAD and
#: export workers keep the 1.5x headroom (not display workers; own caps).
RAM_CAPPED_OPERATIONS = frozenset(HEAVY_OPERATIONS | {
    'mesh.preview.vtk', 'mesh.section.quality', 'mesh.section_batch',
    'export.vtk'})
#: Queue priorities: lower goes first. The preview goes before the checks,
#: because the user is looking at the viewport (CR3 step 2).
PRIORITY_PREVIEW = 0
PRIORITY_INTERACTIVE = 1
PRIORITY_BACKGROUND = 2


# --------------------------------------------------------------------------- #
# The machine
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class MemorySnapshot:
    total: int
    available: int
    wsl_vm: int
    reserve: int
    budget: int
    forced: bool = False

    def to_dict(self) -> dict:
        return {'total_bytes': self.total, 'available_bytes': self.available,
                'wsl_vm_bytes': self.wsl_vm, 'reserve_bytes': self.reserve,
                'budget_bytes': self.budget, 'forced': self.forced}


def _global_memory_status() -> tuple[int, int] | None:
    """``(total, available)`` bytes from ``GlobalMemoryStatusEx``.

    ``available`` is the smaller of the free physical memory and the commit
    charge Windows can still grant (``ullAvailPageFile``): an allocation is
    refused when the commit runs out, whatever the physical memory says.
    MEASURED 2026-10-01 on this machine: 58 GB of physical memory free but
    24 GB of commit left, and a 150 M-cell section admitted on the 58 GB
    failed allocating its 13.4 GiB face list."""
    if sys.platform != 'win32':
        return None
    import ctypes
    from ctypes import wintypes

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [('dwLength', wintypes.DWORD),
                    ('dwMemoryLoad', wintypes.DWORD),
                    ('ullTotalPhys', ctypes.c_ulonglong),
                    ('ullAvailPhys', ctypes.c_ulonglong),
                    ('ullTotalPageFile', ctypes.c_ulonglong),
                    ('ullAvailPageFile', ctypes.c_ulonglong),
                    ('ullTotalVirtual', ctypes.c_ulonglong),
                    ('ullAvailVirtual', ctypes.c_ulonglong),
                    ('ullAvailExtendedVirtual', ctypes.c_ulonglong)]

    status = MEMORYSTATUSEX()
    status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    try:
        ok = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    except (AttributeError, OSError):
        return None
    if not ok:
        return None
    available = int(status.ullAvailPhys)
    if status.ullTotalPageFile:
        available = min(available, int(status.ullAvailPageFile))
    return int(status.ullTotalPhys), available


def physical_memory() -> tuple[int, int]:
    """``(total, available)`` physical memory in bytes."""
    measured = _global_memory_status()
    if measured is not None:
        return measured
    try:
        import psutil

        memory = psutil.virtual_memory()
        return int(memory.total), int(memory.available)
    except Exception:                                       # noqa: BLE001
        return 0, 0


def _vm_working_set_from_tasklist() -> int | None:
    """The WSL VM's working set read by ``tasklist`` (Windows), else ``None``.

    Plan 39 VI14 closing round 2026-10-12. ``psutil.process_iter`` walks every
    process on the machine (965 here: 6 to 9 s) and its Windows calls hold the
    GIL for 100 to 270 ms at a time, so the GUI thread stood still behind it
    while a 6.6 M-cell mesh loaded. A separate process holds no GIL.
    """
    if os.name != 'nt':
        return None
    import subprocess
    try:
        done = subprocess.run(
            ['tasklist', '/FO', 'CSV', '/NH', '/FI', 'IMAGENAME eq vmmem*'],
            capture_output=True, text=True, timeout=20,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except Exception:                                       # noqa: BLE001
        return None
    if done.returncode != 0:
        return None
    total = 0
    for line in done.stdout.splitlines():
        cells = [cell.strip('"') for cell in line.split('","')]
        if len(cells) < 5 or cells[0].lower().removesuffix('.exe')                 not in ('vmmem', 'vmmemwsl'):
            continue
        digits = ''.join(ch for ch in cells[4] if ch.isdigit())
        if digits:
            total += int(digits) * 1024
    return total


_VM_NAMES = ('vmmem', 'vmmem.exe', 'vmmemwsl', 'vmmemwsl.exe')
_vm_cache: tuple[float, int] | None = None


def wsl_vm_working_set(*, max_age: float = 2.0) -> int:
    """Working set of the WSL VM, or 0 when it is not running or unreadable.

    Best effort by design: ``vmmem`` is a protected process on some builds and
    its memory is then unreadable, which counts as zero rather than refusing
    every check on the machine.
    """
    global _vm_cache
    now = time.monotonic()
    if _vm_cache is not None and now - _vm_cache[0] < max_age:
        return _vm_cache[1]
    total = _vm_working_set_from_tasklist()
    if total is not None:
        _vm_cache = (now, total)
        return total
    total = 0
    try:
        import psutil

        for process in psutil.process_iter(['name']):
            name = str(process.info.get('name') or '').lower()
            if name not in _VM_NAMES:
                continue
            try:
                total += int(process.memory_info().rss)
            except Exception:                               # noqa: BLE001
                continue
    except Exception:                                       # noqa: BLE001
        total = 0
    _vm_cache = (now, total)
    return total


def _env_bytes(name: str) -> int | None:
    value = os.environ.get(name, '').strip()
    if not value:
        return None
    try:
        return max(0, int(float(value)))
    except ValueError:
        logger.warning('%s=%r is not a byte count; ignored', name, value)
        return None


def snapshot() -> MemorySnapshot:
    """What the machine can give a worker now. Blocking; call off the loop."""
    total, available = physical_memory()
    forced = _env_bytes(ENV_BUDGET)
    if forced is not None:
        return MemorySnapshot(total, available, 0, GUI_RESERVE_BYTES,
                              forced, forced=True)
    vm = wsl_vm_working_set()
    # DP-6401: "available" already leaves out the pages the VM holds; the
    # VM's working set is reported, not subtracted a second time.
    budget = max(0, available - GUI_RESERVE_BYTES)
    return MemorySnapshot(total, available, vm, GUI_RESERVE_BYTES, budget)


_snapshot_cache: tuple[float, MemorySnapshot] | None = None


def cached_snapshot(*, max_age: float = 2.0) -> MemorySnapshot:
    """:func:`snapshot`, reused for ``max_age`` seconds (for code that asks
    often, e.g. a panel deciding whether to offer a full read)."""
    global _snapshot_cache
    now = time.monotonic()
    if _snapshot_cache is not None and now - _snapshot_cache[0] < max_age:
        return _snapshot_cache[1]
    measured = snapshot()
    _snapshot_cache = (now, measured)
    return measured


def quick_snapshot() -> MemorySnapshot:
    """:func:`snapshot` without walking every process for the WSL VM: the
    VM's size from the last walk if there was one, else 0.

    For the free-RAM checks that replace fixed cell caps (2026-10-01), which
    run in workers and on the window's thread: the walk MEASURED 14-22 s on
    this machine with ~900 processes, longer than the work it would admit.
    """
    if _env_bytes(ENV_BUDGET) is not None:
        return snapshot()
    total, available = physical_memory()
    vm = int(_vm_cache[1]) if _vm_cache is not None else 0
    # DP-6401: the VM's pages are already out of "available".
    return MemorySnapshot(total, available, vm, GUI_RESERVE_BYTES,
                          max(0, available - GUI_RESERVE_BYTES))


_TOLD: ContextVar[list | None] = ContextVar('memory_refusals', default=None)


@contextmanager
def refusals_told():
    """Collect what `memory_refusal` refuses in this block, in one list.

    DP-8222. The checks of a finished mesh are left out where the free RAM
    cannot hold them; that stood in the log only, and the mesh read as good.
    """
    told: list[str] = []
    token = _TOLD.set(told)
    try:
        yield told
    finally:
        _TOLD.reset(token)


def memory_refusal(what: str, needed: int,
                   snapshot_: MemorySnapshot | None = None) -> str | None:
    """Why ``what`` cannot take ``needed`` bytes now, or ``None`` if it can.

    The only refusal a mesh operation of any cell count gets: the RAM it
    needs against the RAM that is free, both stated.
    """
    measured = snapshot_ if snapshot_ is not None else quick_snapshot()
    if not measured.forced and measured.total <= 0:
        return None             # the memory could not be read: no refusal
    if int(needed) <= measured.budget:
        return None
    refusal = ('{0} needs about {1} of RAM and {2} is free ({3} available, '
               '{4} held by WSL, {5} kept for the window)').format(
                   what, format_bytes(needed), format_bytes(measured.budget),
                   format_bytes(measured.available),
                   format_bytes(measured.wsl_vm),
                   format_bytes(measured.reserve))
    told = _TOLD.get()
    if told is not None and refusal not in told:
        told.append(refusal)
    return refusal


# --------------------------------------------------------------------------- #
# The mesher: what it costs per cell, and what the WSL VM can give it
# --------------------------------------------------------------------------- #

#: THE ONE PLACE the mesher's per-cell cost is set. What a mesher in WSL holds
#: at its peak, per cell (snappy) or element (Gmsh). Replaces the fixed
#: 50 M-element / 50 M-cell refusals (2026-10-01).
#: gmsh: MEASURED 2026-10-01 on this machine, a unit box meshed by Gmsh
#: 4.15.2 in WSL: Delaunay (the default) 2.37 M elements peaked at 1.30 GB
#: and 5.44 M at 2.82 GB (520-560 bytes an element, 495 at the margin); HXT
#: 2.07 M at 0.46 GB, 220 an element. snappy: MEASURED 2026-10-05 (plan 37
#: #7) on OpenFOAM 13 in WSL, castellation of a 0.5 x 0.5 x 0.15 m box: a
#: 751,060-cell background filled at 40 mm peaked at 911 MB maximum RSS
#: (1,242 bytes a background cell); a 94,987-cell coarse far field refined to
#: 285,105 cells peaked at 452 MB. Rounded to 1,200 bytes a cell.
#: Plan 50 IP21 (DP-6402): both figures come from meshes of 0.75 M and 5.4 M
#: cells, castellation only. snappy RE-MEASURED 2026-11-14 (Plan 50 Step 6,
#: DP-6402): the elbow at a 0.9 mm base cell, 3 wall layers, 4 cores, 22.5 M
#: cells after layers (15.4 M before). The largest castellation rank peaked at
#: 10.2 GB, taken x4 (the ranks' sum, an upper estimate) = 39 GiB, 1,846 bytes
#: a final cell; the serial reconstructPar peaked at 21.4 GB (950 a cell).
#: x1.1 margin -> 2,050. Gmsh is not re-measured at 20 M+ yet.
#: ``python scripts/measure_mesher_bytes_per_cell.py --run <logs folder>``
#: reads a finished run's logs and prints the replacement for this line.
#: Change the numbers here and nowhere else.
MESHER_BYTES_PER_CELL = {'gmsh': 600.0, 'snappy': 2050.0}
#: What a mesher costs before its cells: the process and the geometry.
MESHER_FIXED_BYTES = 256 * MIB

#: How long the gate waits for the WSL VM's figures before it uses the
#: Windows figure (DP-6400). The default reader answers from a cache.
VM_READ_TIMEOUT_SECONDS = 1.0
#: A ``vmmem`` reading younger than this that found no VM process means the
#: VM is stopped, so its configured limit applies.
VM_STOPPED_EVIDENCE_SECONDS = 60.0


def mesher_memory_needed(engine: str, cells: int | float) -> int:
    """Bytes of RAM a ``engine`` mesh of ``cells`` cells/elements needs."""
    per_cell = MESHER_BYTES_PER_CELL.get(engine,
                                         max(MESHER_BYTES_PER_CELL.values()))
    return int(MESHER_FIXED_BYTES + per_cell * max(0.0, float(cells)))


@dataclass(frozen=True)
class WslVmMemory:
    """The WSL 2 VM's memory, as the mesher inside it sees it (DP-6400).

    ``total`` is the VM's ``MemTotal`` when it runs, else the limit it will
    start with (``.wslconfig`` ``memory=``, by default half the host's RAM);
    ``available`` is its ``MemAvailable``, or the whole limit when stopped.
    ``source`` is ``meminfo``, ``wslconfig`` or ``default``.
    """

    total: int
    available: int
    running: bool
    source: str


_SIZE_UNITS = (('TIB', 1024 ** 4), ('GIB', GIB), ('MIB', MIB), ('KIB', 1024),
               ('TB', 1024 ** 4), ('GB', GIB), ('MB', MIB), ('KB', 1024),
               ('T', 1024 ** 4), ('G', GIB), ('M', MIB), ('K', 1024),
               ('B', 1))


def parse_wslconfig_memory(text: str) -> int | None:
    """Bytes of ``memory=`` in the ``[wsl2]`` section of a ``.wslconfig``."""
    section = ''
    for raw in str(text or '').splitlines():
        line = raw.split('#', 1)[0].split(';', 1)[0].strip()
        if not line:
            continue
        if line.startswith('[') and line.endswith(']'):
            section = line[1:-1].strip().lower()
            continue
        key, separator, value = line.partition('=')
        if section != 'wsl2' or not separator or key.strip().lower() != 'memory':
            continue
        value = value.strip().strip('"').replace(' ', '').upper()
        scale = 1
        for suffix, factor in _SIZE_UNITS:
            if value.endswith(suffix):
                value, scale = value[:-len(suffix)], factor
                break
        try:
            return int(float(value) * scale) or None
        except ValueError:
            return None
    return None


def wsl_vm_limit() -> tuple[int, str] | None:
    """``(bytes, source)`` the VM may grow to: ``.wslconfig`` ``memory=``,
    else WSL's default of half the host's physical memory."""
    profile = os.environ.get('USERPROFILE') or os.path.expanduser('~')
    try:
        with open(os.path.join(profile, '.wslconfig'), encoding='utf-8',
                  errors='replace') as handle:
            configured = parse_wslconfig_memory(handle.read())
    except OSError:
        configured = None
    if configured:
        return configured, 'wslconfig'
    total, _available = physical_memory()
    return (total // 2, 'default') if total > 0 else None


def default_wsl_vm_memory() -> WslVmMemory | None:
    """The VM's figures without calling ``wsl.exe``. Never blocks.

    The last probe of the meshing distro
    (``core.execution.resources.meshing_host``, which reads its
    ``/proc/meminfo``) while it is fresh; the configured or default limit when
    a recent ``vmmem`` reading found no VM running; else ``None`` (then the
    gate uses the Windows figure and says so)."""
    if os.name != 'nt':
        return None
    from foammesh.core.execution import resources

    host = resources.meshing_host()
    fresh = (time.monotonic() - float(host.probed_at or 0.0)
             < resources.HOST_FACTS_TTL_SECONDS)
    if (str(host.source).startswith('wsl') and fresh
            and host.memory_total_bytes and host.memory_available_bytes):
        return WslVmMemory(int(host.memory_total_bytes),
                           int(host.memory_available_bytes), True, 'meminfo')
    cache = _vm_cache
    if (cache is not None and int(cache[1]) == 0
            and time.monotonic() - cache[0] < VM_STOPPED_EVIDENCE_SECONDS):
        limit = wsl_vm_limit()
        if limit is not None:
            return WslVmMemory(limit[0], limit[0], False, limit[1])
    limit = wsl_vm_limit()
    if limit is not None and limit[1] == 'wslconfig':
        # Plan 56. Not probed yet, but .wslconfig says what it can never pass.
        return WslVmMemory(limit[0], limit[0], False, 'wslconfig-unread')
    return None


#: The seam the gate reads the VM through: ``() -> WslVmMemory | None``.
#: Tests replace it (or pass ``vm_reader=``) so they need no WSL.
wsl_vm_memory_reader = default_wsl_vm_memory


@dataclass(frozen=True)
class MesherBudget:
    """What a mesher in the WSL VM may use now, and why (DP-6400)."""

    budget: int
    windows: MemorySnapshot
    vm: WslVmMemory | None = None
    windows_room: int = 0
    vm_room: int | None = None
    limited_by: str = 'windows'
    fallback: bool = False
    fallback_reason: str = ''

    def describe(self) -> str:
        windows = self.windows
        if windows.forced:
            return 'forced budget'
        if self.fallback or self.vm is None:
            return ('{0} available on Windows, {1} kept for the window; '
                    'WSL VM memory could not be read ({2}), so the Windows '
                    'figure is used').format(
                        format_bytes(windows.available),
                        format_bytes(windows.reserve),
                        self.fallback_reason or 'no reading')
        vm = self.vm
        if vm.running:
            vm_text = 'the WSL VM has {0} available of {1}'.format(
                format_bytes(vm.available), format_bytes(vm.total))
        elif vm.source == 'wslconfig-unread':
            vm_text = 'WSL may use at most {0} (.wslconfig)'.format(
                format_bytes(vm.total))
        else:
            vm_text = 'the WSL VM is stopped and may grow to {0} ({1})'.format(
                format_bytes(vm.total),
                '.wslconfig' if vm.source == 'wslconfig'
                else 'half the RAM, the WSL default')
        return ('{0}; Windows can give it {1} ({2} available, {3} kept for '
                'the window)').format(
                    vm_text, format_bytes(self.windows_room),
                    format_bytes(windows.available),
                    format_bytes(windows.reserve))

    def limit_place(self) -> str:
        """Plan 56. Where WSL's memory limit is set, when it is the one that
        binds; '' when Windows' free memory does."""
        if self.limited_by != 'wsl':
            return ''
        from foammesh.core import solver_environment
        return solver_environment.memory_limit_place()


def mesher_budget(windows: MemorySnapshot, vm: WslVmMemory | None, *,
                  fallback_reason: str = '') -> MesherBudget:
    """The mesher's budget from fixed readings. Pure arithmetic (DP-6400).

    * Windows' side: what Windows can still give the VM -- its available
      memory less the window's reserve -- plus what the VM already holds on
      the host (``vmmem``) but has free inside it (held minus in use). The
      VM's working set is not taken off "available": it is not in it
      (DP-6401).
    * The VM's side: its ``MemAvailable`` when running, its limit when not.

    The budget is the smaller. With no VM figure it is the Windows figure.
    """
    windows_room = max(0, int(windows.available) - int(windows.reserve))
    if windows.forced:
        return MesherBudget(int(windows.budget), windows, vm,
                            int(windows.budget), None, 'forced')
    if vm is None:
        return MesherBudget(windows_room, windows, None, windows_room, None,
                            'windows', True, fallback_reason or 'no reading')
    if vm.running:
        in_use = max(0, int(vm.total) - int(vm.available))
        windows_room += max(0, int(windows.wsl_vm) - in_use)
    vm_room = max(0, int(vm.available))
    if vm_room < windows_room:
        return MesherBudget(vm_room, windows, vm, windows_room, vm_room, 'wsl')
    return MesherBudget(windows_room, windows, vm, windows_room, vm_room,
                        'windows')


def _read_vm(reader, timeout: float) -> tuple[WslVmMemory | None, str]:
    """``reader()`` under ``timeout`` seconds on a daemon thread, so a wedged
    read never holds the caller; ``(None, why)`` when it gives no figure."""
    import threading

    box: dict = {}

    def work():
        try:
            box['value'] = reader()
        except Exception as error:                          # noqa: BLE001
            box['error'] = error

    thread = threading.Thread(target=work, name='foammesh-vm-memory',
                              daemon=True)
    thread.start()
    thread.join(max(0.0, float(timeout)))
    if thread.is_alive():
        logger.warning('WSL VM memory read did not answer in %.1f s; the '
                       'Windows figure is used', timeout)
        return None, f'the read did not answer in {timeout:g} s'
    if 'error' in box:
        logger.warning('WSL VM memory read failed: %s; the Windows figure is '
                       'used', box['error'])
        return None, f'the read failed: {box["error"]}'
    value = box.get('value')
    if value is None:
        return None, ('the mesher runs on this machine' if os.name != 'nt'
                      else 'the VM is running and has not been probed yet')
    return value, ''


def mesher_budget_now(snapshot_: MemorySnapshot | None = None, *,
                      vm_reader=None,
                      timeout: float = VM_READ_TIMEOUT_SECONDS
                      ) -> MesherBudget:
    """:func:`mesher_budget` from the current readings (or the given Windows
    one). ``vm_reader`` defaults to :data:`wsl_vm_memory_reader`."""
    windows = snapshot_ if snapshot_ is not None else quick_snapshot()
    if windows.forced:
        return mesher_budget(windows, None)
    vm, why = _read_vm(vm_reader or wsl_vm_memory_reader, timeout)
    return mesher_budget(windows, vm, fallback_reason=why)


def _stale(budget: MesherBudget) -> bool:
    """DP-9364. A refusal that rests on the VM's free memory: read it again.

    The figure is the last probe's, up to five minutes old, and another run
    may have filled the VM and freed it since. True when a new probe answered.
    """
    if not (budget.limited_by == 'wsl' and budget.vm is not None
            and budget.vm.running
            and wsl_vm_memory_reader is default_wsl_vm_memory):
        return False
    from foammesh.core.execution import resources

    return resources.reprobe_meshing_host() is not None


def mesher_memory_refusal(engine: str, cells: int | float,
                          snapshot_: MemorySnapshot | None = None, *,
                          vm_reader=None) -> str | None:
    """Why the machine cannot mesh ``cells`` cells with ``engine`` now, or
    ``None``. The mesher runs inside the WSL VM, so it is measured against
    the VM's own figures as well as what Windows can give the VM
    (:func:`mesher_budget`, DP-6400)."""
    windows = snapshot_ if snapshot_ is not None else quick_snapshot()
    if not windows.forced and windows.total <= 0:
        return None             # the memory could not be read: no refusal
    budget = mesher_budget_now(windows, vm_reader=vm_reader)
    needed = mesher_memory_needed(engine, cells)
    if needed > budget.budget and vm_reader is None and _stale(budget):
        budget = mesher_budget_now(windows)
    if needed <= budget.budget:
        return None
    text = ('a mesh of about {0:,} {1} needs about {2} of RAM and {3} is free '
            '({4})').format(int(cells),
                            'elements' if engine == 'gmsh' else 'cells',
                            format_bytes(needed), format_bytes(budget.budget),
                            budget.describe())
    place = budget.limit_place()
    return f'{text}. {place.rstrip(".")}' if place else text


def mesher_memory_now() -> tuple[int, str]:
    """``(bytes a mesher may take now, what WSL limits it to)`` for an
    estimate; ``(0, '')`` when no memory figure can be read. The second is ''
    unless WSL's own limit is the one that binds (Plan 56)."""
    try:
        windows = quick_snapshot()
        if not windows.forced and windows.total <= 0:
            return 0, ''
        budget = mesher_budget_now(windows)
    except Exception:                                       # noqa: BLE001
        logger.warning('No memory reading for the estimate', exc_info=True)
        return 0, ''
    place = budget.limit_place()
    if not place:
        return max(1, int(windows.available)), ''
    return max(1, budget.budget), place


#: Plan 50 IP3 (DP-6231). The largest cell count FoamMesh writes as a mesher
#: limit. OpenFOAM counts cells in a ``label``; FoamMesh's runtime is
#: OpenFOAM Foundation 13 built with the default ``WM_LABEL_SIZE=32`` (nothing
#: in FoamMesh assumes a 64-bit label), so a count must stay below 2^31 - 1 =
#: 2,147,483,647. 2,000,000,000 leaves room for the cells snappyHexMesh adds
#: in the refinement iteration that crosses its limit.
SAFE_MAX_CELLS = 2_000_000_000


def mesher_cell_capacity(engine: str,
                         snapshot_: MemorySnapshot | None = None, *,
                         vm_reader=None) -> int | None:
    """How many cells (snappy) or elements (Gmsh) the free memory holds now,
    by the same budget and per-cell figure :func:`mesher_memory_refusal`
    refuses with (the WSL VM's figures, DP-6400), at most
    :data:`SAFE_MAX_CELLS`; ``None`` when the machine gives no memory figure.
    Plan 50 IP3: what a mesher limit the user did not type is derived from,
    so it is a RAM limit and never a fixed count."""
    try:
        measured = snapshot_ if snapshot_ is not None else quick_snapshot()
    except Exception:                                       # noqa: BLE001
        logger.warning('No memory reading for the mesher cell limit',
                       exc_info=True)
        return None
    if not measured.forced and measured.total <= 0 and measured.available <= 0:
        return None
    budget = mesher_budget_now(measured, vm_reader=vm_reader).budget
    per_cell = MESHER_BYTES_PER_CELL.get(engine,
                                         max(MESHER_BYTES_PER_CELL.values()))
    cells = int(max(0, budget - MESHER_FIXED_BYTES) // per_cell)
    return min(SAFE_MAX_CELLS, cells)


# --------------------------------------------------------------------------- #
# Estimates
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Estimate:
    operation: str
    peak_bytes: int
    counts: dict = field(default_factory=dict)
    basis: str = ''

    def to_dict(self) -> dict:
        return {'operation': self.operation, 'peak_bytes': self.peak_bytes,
                'counts': dict(self.counts), 'basis': self.basis}


def estimate_peak_bytes(operation: str, counts: dict | None) -> Estimate:
    """Peak memory ``operation`` needs for a mesh with these header counts.

    ``counts`` is :meth:`MeshCounts.to_dict` or ``None`` when no header could
    be read -- then the estimate is the fixed cost only, and the worker's own
    reader produces the same refusal (missing mesh, binary format...) the
    in-process reader always did.
    """
    counts = dict(counts or {})
    if (operation == 'mesh.volume' and counts.get('cells')
            and not counts.get('faces') and not counts.get('points')):
        # Callers that know only the cell count (the cut tool's offer of
        # "Load full volume") are sized as a hex mesh: 3 faces, 1 point and
        # ~110 bytes of binary list files a cell -- the measured boxes.
        cells = int(counts['cells'])
        counts.update(faces=3 * cells, points=cells,
                      file_bytes={'lists': 110 * cells})
    factors = PEAK_FACTORS.get(operation, {'fixed': 64 * MIB})
    if operation == 'mesh.preview' and counts.get('bounded') is False:
        factors = PEAK_FACTORS['mesh.preview.vtk']
    peak = WORKER_FLOOR_BYTES / 2 + factors.get('fixed', 0)
    parts = []
    files = counts.get('file_bytes') or {}
    if 'file' in factors and files:
        if (operation in ('quality.fidelity', 'mesh.preview')
                and factors is not PEAK_FACTORS['mesh.preview.vtk']):
            read = (int(files.get('faces', 0))
                    + int(files.get('points', 0)) + int(files.get('boundary', 0)))
        else:
            read = sum(int(value) for value in files.values())
        peak += factors['file'] * read
        parts.append(f'{factors["file"]:g} × {read} file bytes')
    for key in ('faces', 'boundary_faces', 'points', 'cells'):
        if key in factors and counts.get(key):
            peak += factors[key] * int(counts[key])
            parts.append(f'{factors[key]:g} × {int(counts[key])} {key}')
    if operation == 'mesh.preview' and counts.get('face_zone_bytes'):
        for key, factor in FACE_ZONE_FACTORS.items():
            if counts.get(key):
                peak += factor * int(counts[key])
        parts.append('a full read for the face zones')
    return Estimate(operation, int(peak), counts,
                    ' + '.join(parts) or 'fixed cost only')


# --------------------------------------------------------------------------- #
# Admission
# --------------------------------------------------------------------------- #

class OverBudget(Exception):
    """The worker was not started: the estimate exceeds the free memory of
    the device it needs -- the PC's RAM, or (DP-5715) the dedicated memory of
    the discrete GPU that draws the viewport, for what is uploaded to it."""

    reason = 'over_budget'

    def __init__(self, estimate: Estimate, snapshot_: MemorySnapshot, *,
                 device: DrawingDevice | None = None, gpu_bytes: int = 0):
        self.estimate = estimate
        self.snapshot = snapshot_
        self.device = device
        self.gpu_bytes = int(gpu_bytes or 0)
        #: Which memory ran short: ``'ram'`` or ``'gpu'``.
        self.pool = 'gpu' if device is not None and self.gpu_bytes else 'ram'
        if self.pool == 'gpu':
            message = ('{0} needs about {1} of graphics memory and the {2} '
                       'has {3}'.format(
                           estimate.operation, format_bytes(self.gpu_bytes),
                           device.name or 'graphics card',
                           format_bytes(device.memory_bytes)))
        else:
            message = (
                '{0} needs about {1} and {2} is free for it ({3} available, '
                '{4} held by WSL, {5} kept for the window)'.format(
                    estimate.operation, format_bytes(estimate.peak_bytes),
                    format_bytes(snapshot_.budget),
                    format_bytes(snapshot_.available),
                    format_bytes(snapshot_.wsl_vm),
                    format_bytes(snapshot_.reserve)))
        super().__init__(message)

    @property
    def needed_bytes(self) -> int:
        return self.gpu_bytes if self.pool == 'gpu' else int(
            self.estimate.peak_bytes)

    @property
    def free_bytes(self) -> int:
        if self.pool == 'gpu':
            return int(self.device.memory_bytes)
        return int(self.snapshot.budget)

    def plain(self) -> str:
        """Need against free on the device that is short, in plain words:
        "it needs about 9.8 GB and this PC has 6.1 GB of RAM free"."""
        if self.pool == 'gpu':
            return ('it needs about {0} of graphics memory and the {1} has '
                    'only {2}'.format(format_bytes(self.gpu_bytes),
                                      self.device.name or 'graphics card',
                                      format_bytes(self.device.memory_bytes)))
        return 'it needs about {0} and this PC has {1} of RAM free'.format(
            format_bytes(self.estimate.peak_bytes),
            format_bytes(self.snapshot.budget))

    def to_dict(self) -> dict:
        data = {'reason': self.reason, 'message': str(self),
                'estimate': self.estimate.to_dict(),
                'budget': self.snapshot.to_dict(), 'pool': self.pool,
                'needed_bytes': self.needed_bytes,
                'free_bytes': self.free_bytes}
        if self.device is not None:
            data['device'] = self.device.to_dict()
            data['gpu_bytes'] = self.gpu_bytes
        return data


def format_bytes(value: int) -> str:
    value = float(value)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if abs(value) < 1024 or unit == 'GB':
            return f'{value:.0f} {unit}' if unit in ('B', 'KB') \
                else f'{value:.1f} {unit}'
        value /= 1024
    return f'{value:.1f} GB'


@dataclass
class Grant:
    """Permission to run one worker, with the memory cap it runs under."""

    operation: str
    estimate: Estimate
    cap_bytes: int
    snapshot: MemorySnapshot
    heavy: bool
    _controller: 'AdmissionController | None' = None
    _released: bool = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        if self._controller is not None and self.heavy:
            self._controller._release_heavy()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        self.release()
        return False

    def to_dict(self) -> dict:
        return {'operation': self.operation, 'cap_bytes': self.cap_bytes,
                'heavy': self.heavy, 'estimate': self.estimate.to_dict(),
                'budget': self.snapshot.to_dict()}


def cap_for(estimate: Estimate, snapshot_: MemorySnapshot,
            operation: str | None = None) -> int:
    """The Job Object limit a granted worker runs under.

    ``operation``: the one admitted, when it differs from the estimate's row
    (the section is admitted as ``mesh.section`` with a
    ``mesh.section.quality`` estimate). A named :data:`ENV_WORKER_CAP` wins
    over everything."""
    forced = _env_bytes(ENV_WORKER_CAP)
    if forced is not None:
        return forced
    wanted = max(int(estimate.peak_bytes * CAP_HEADROOM), WORKER_FLOOR_BYTES)
    ram_capped = (estimate.operation in RAM_CAPPED_OPERATIONS
                  or operation in RAM_CAPPED_OPERATIONS)
    if snapshot_.budget > 0:
        if ram_capped:
            # DP-5714 / DP-5715. Only the free RAM limits these: the estimate
            # admits or refuses up front, and a worker that needs more than
            # it said may use what is free rather than die at 1.5x a guess.
            return int(max(snapshot_.budget, WORKER_FLOOR_BYTES))
        wanted = min(wanted, max(snapshot_.budget, estimate.peak_bytes))
    return int(wanted)


def free_ram(snapshot_: MemorySnapshot) -> int:
    """The RAM free for a worker: available - GUI reserve (or the
    forced budget). "Build anyway" raises ``budget``; this is the real one."""
    if snapshot_.forced:
        return int(snapshot_.budget)
    # DP-6401: the VM's pages are already out of "available".
    return max(0, int(snapshot_.available) - int(snapshot_.reserve))


def ran_out_text(cap_bytes: int, snapshot_: MemorySnapshot | None) -> str:
    """Why a worker that reached its cap stopped, as need against free.

    DP-5715: never "the N GB it was given". A display worker's cap is the
    free RAM, so the sentence says that is what it needed more than; a cap
    named by :data:`ENV_WORKER_CAP` is named as that."""
    forced = _env_bytes(ENV_WORKER_CAP)
    if forced is not None and int(cap_bytes or 0) == forced:
        return ('it needed more than {0}, the memory limit set by {1}'
                ).format(format_bytes(forced), ENV_WORKER_CAP)
    free = free_ram(snapshot_) if snapshot_ is not None else 0
    if free <= 0:
        free = int(cap_bytes or 0)
    if cap_bytes and int(cap_bytes) > free * 1.05:
        return ('it needed more than {0}, and this PC has {1} of RAM free'
                ).format(format_bytes(cap_bytes), format_bytes(free))
    return 'it needed more than the {0} of RAM this PC has free'.format(
        format_bytes(free))


@dataclass(frozen=True)
class DrawingDevice:
    """The device that draws the viewport, as far as memory goes (DP-5715).

    ``kind`` is the GPU tier (``gpu_profile``: discrete, integrated,
    software, unknown). A discrete card has its own ``memory_bytes``
    (dedicated video memory) for what is uploaded to it; anything else draws
    out of the PC's RAM, so its limit is the free RAM."""

    name: str = ''
    kind: str = 'unknown'
    memory_bytes: int = 0

    @property
    def own_memory(self) -> bool:
        return self.kind == 'discrete' and int(self.memory_bytes) > 0

    def to_dict(self) -> dict:
        return {'name': self.name, 'kind': self.kind,
                'memory_bytes': int(self.memory_bytes),
                'pool': 'gpu' if self.own_memory else 'ram'}


class AdmissionController:
    """One heavy worker at a time, in priority order, within the budget."""

    def __init__(self, *, snapshot_fn=None):
        self._snapshot_fn = snapshot_fn or snapshot
        self._heavy_busy = False
        self._waiters: list[tuple[int, int, asyncio.Future]] = []
        self._sequence = itertools.count()

    @property
    def busy(self) -> bool:
        return self._heavy_busy

    @property
    def queued(self) -> int:
        return sum(1 for *_rest, future in self._waiters if not future.done())

    async def admit(self, operation: str, estimate: Estimate, *,
                    priority: int = PRIORITY_INTERACTIVE,
                    budget_override: int | None = None,
                    device: DrawingDevice | None = None,
                    gpu_bytes: int = 0) -> Grant:
        """Wait for the heavy slot, then grant or refuse with the numbers.

        The budget is measured when the slot is reached, not when the request
        was queued: the job ahead may have been a WSL run that left the VM
        holding gigabytes.

        DP-5715. Refused only when the need exceeds the free memory of the
        device: the worker's estimate against the free RAM; and, when a
        discrete GPU draws the viewport (``device.own_memory``),
        ``gpu_bytes`` -- what the result uploads to it -- against its
        dedicated memory. On integrated graphics or an unknown device the
        picture is drawn out of the PC's RAM, so the RAM is the only pool.
        """
        heavy = operation in HEAVY_OPERATIONS
        if heavy:
            await self._acquire_heavy(priority)
        try:
            measured = await asyncio.to_thread(self._snapshot_fn)
            if budget_override is not None:
                # CR3 "Build anyway": the user raised the budget knowingly.
                measured = dataclasses.replace(
                    measured, budget=int(budget_override))
            if estimate.peak_bytes > measured.budget:
                raise OverBudget(estimate, measured)
            if (budget_override is None and device is not None
                    and device.own_memory
                    and int(gpu_bytes or 0) > int(device.memory_bytes)):
                raise OverBudget(estimate, measured, device=device,
                                 gpu_bytes=int(gpu_bytes))
            cap = cap_for(estimate, measured, operation)
            if budget_override is not None and _env_bytes(ENV_WORKER_CAP) is None:
                # "Build anyway" raises the worker's cap to the raised budget
                # too: an estimate that was low must not end the run short of
                # it after the user asked for it knowingly.
                cap = max(cap, int(budget_override))
            return Grant(operation, estimate, cap, measured, heavy, self)
        except BaseException:
            if heavy:
                self._release_heavy()
            raise

    async def _acquire_heavy(self, priority: int) -> None:
        if not self._heavy_busy and not self.queued:
            self._heavy_busy = True
            return
        future = asyncio.get_running_loop().create_future()
        entry = (int(priority), next(self._sequence), future)
        self._waiters.append(entry)
        self._waiters.sort(key=lambda item: (item[0], item[1]))
        try:
            await future
        except BaseException:
            if entry in self._waiters:
                self._waiters.remove(entry)
            if future.done() and not future.cancelled():
                # Handed the slot as we were cancelled: pass it on.
                self._release_heavy()
            raise

    def _release_heavy(self) -> None:
        while self._waiters:
            _priority, _sequence, future = self._waiters.pop(0)
            if future.done():
                continue
            future.set_result(True)
            return                  # the slot passes straight to the waiter
        self._heavy_busy = False


_controller: AdmissionController | None = None


def controller() -> AdmissionController:
    """The process-wide admission controller."""
    global _controller
    if _controller is None:
        _controller = AdmissionController()
    return _controller


def reset_controller() -> None:
    """Tests only: forget queued and granted work."""
    global _controller
    _controller = None


# --------------------------------------------------------------------------- #
# Job Objects
# --------------------------------------------------------------------------- #

JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001


class JobObjectError(OSError):
    pass


def _job_structures():
    import ctypes
    from ctypes import wintypes

    class BASIC(ctypes.Structure):
        _fields_ = [('PerProcessUserTimeLimit', ctypes.c_int64),
                    ('PerJobUserTimeLimit', ctypes.c_int64),
                    ('LimitFlags', wintypes.DWORD),
                    ('MinimumWorkingSetSize', ctypes.c_size_t),
                    ('MaximumWorkingSetSize', ctypes.c_size_t),
                    ('ActiveProcessLimit', wintypes.DWORD),
                    ('Affinity', ctypes.c_size_t),
                    ('PriorityClass', wintypes.DWORD),
                    ('SchedulingClass', wintypes.DWORD)]

    class IO(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in (
            'ReadOperationCount', 'WriteOperationCount', 'OtherOperationCount',
            'ReadTransferCount', 'WriteTransferCount', 'OtherTransferCount')]

    class EXTENDED(ctypes.Structure):
        _fields_ = [('BasicLimitInformation', BASIC),
                    ('IoInfo', IO),
                    ('ProcessMemoryLimit', ctypes.c_size_t),
                    ('JobMemoryLimit', ctypes.c_size_t),
                    ('PeakProcessMemoryUsed', ctypes.c_size_t),
                    ('PeakJobMemoryUsed', ctypes.c_size_t)]

    return EXTENDED


def job_objects_supported() -> bool:
    return sys.platform == 'win32'


class JobObject:
    """A Windows Job Object that caps each member's committed memory.

    ``KILL_ON_JOB_CLOSE`` means the worker dies with this handle -- so with
    the GUI process, even when that process is killed and never runs its
    cleanup.

    DP-7065: a *memory_limit_bytes* of 0 sets no cap, only the kill on close
    (the wrap child, whose grid is already bounded by its own estimate).
    """

    def __init__(self, memory_limit_bytes: int):
        if not job_objects_supported():
            raise JobObjectError('Job Objects exist only on Windows')
        import ctypes

        self._ctypes = ctypes
        self._kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        self._kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        self._kernel32.OpenProcess.restype = ctypes.c_void_p
        for name in ('SetInformationJobObject', 'QueryInformationJobObject'):
            getattr(self._kernel32, name).argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                ctypes.c_uint32] + (
                    [ctypes.c_void_p] if name.startswith('Query') else [])
        self._kernel32.AssignProcessToJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p]
        self._kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        self.limit = int(memory_limit_bytes)
        self._handle = self._kernel32.CreateJobObjectW(None, None)
        if not self._handle:
            raise JobObjectError(ctypes.get_last_error(),
                                 'CreateJobObjectW failed')
        info = _job_structures()()
        info.BasicLimitInformation.LimitFlags = (
            (JOB_OBJECT_LIMIT_PROCESS_MEMORY if self.limit > 0 else 0)
            | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
        info.ProcessMemoryLimit = max(self.limit, 0)
        if not self._kernel32.SetInformationJobObject(
                self._handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info), ctypes.sizeof(info)):
            error = ctypes.get_last_error()
            self.close()
            raise JobObjectError(error, 'SetInformationJobObject failed')

    def assign(self, pid: int) -> None:
        ctypes = self._ctypes
        process = self._kernel32.OpenProcess(
            _PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, int(pid))
        if not process:
            raise JobObjectError(ctypes.get_last_error(),
                                 f'OpenProcess({pid}) failed')
        try:
            if not self._kernel32.AssignProcessToJobObject(
                    self._handle, process):
                raise JobObjectError(ctypes.get_last_error(),
                                     'AssignProcessToJobObject failed')
        finally:
            self._kernel32.CloseHandle(process)

    def peak_process_memory(self) -> int:
        """Largest commit any member reached, in bytes (0 if unreadable)."""
        if not self._handle:
            return 0
        ctypes = self._ctypes
        info = _job_structures()()
        returned = ctypes.c_uint32(0)
        if not self._kernel32.QueryInformationJobObject(
                self._handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info), ctypes.sizeof(info),
                ctypes.byref(returned)):
            return 0
        return int(info.PeakProcessMemoryUsed)

    def cpu_seconds(self) -> float:
        """User plus kernel time every member has used (-1 if unreadable).

        A worker that reached its cap and stopped using the processor is
        wedged, not measuring: an allocation failed somewhere Python could
        not turn into a ``MemoryError`` (a thread start, an import).
        """
        if not self._handle:
            return -1.0
        ctypes = self._ctypes

        class ACCOUNTING(ctypes.Structure):
            _fields_ = [('TotalUserTime', ctypes.c_int64),
                        ('TotalKernelTime', ctypes.c_int64),
                        ('ThisPeriodTotalUserTime', ctypes.c_int64),
                        ('ThisPeriodTotalKernelTime', ctypes.c_int64),
                        ('TotalPageFaultCount', ctypes.c_uint32),
                        ('TotalProcesses', ctypes.c_uint32),
                        ('ActiveProcesses', ctypes.c_uint32),
                        ('TotalTerminatedProcesses', ctypes.c_uint32)]

        info = ACCOUNTING()
        returned = ctypes.c_uint32(0)
        if not self._kernel32.QueryInformationJobObject(
                self._handle, _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
                ctypes.byref(info), ctypes.sizeof(info),
                ctypes.byref(returned)):
            return -1.0
        return (info.TotalUserTime + info.TotalKernelTime) / 1e7

    def close(self) -> None:
        handle, self._handle = getattr(self, '_handle', None), None
        if handle:
            self._kernel32.CloseHandle(handle)

    def __del__(self):
        try:
            self.close()
        except Exception:                                   # noqa: BLE001
            pass
