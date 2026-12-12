"""CPU and memory of the place the meshers run in (Plan 57 TB2).

One source at a time, the one the Solver Environment setting names:

* **WSL, while FoamMesh meshes in it**: read from inside (``/proc/stat`` and
  ``/proc/meminfo``) by one child that answers every two seconds and ends with
  the run, or with FoamMesh.
* **WSL, at every other time**: read from Windows, off the ``vmmemWSL``
  process. A ``wsl.exe`` call would boot a stopped WSL and would keep an idle
  one from ever shutting itself down, so none is made. WSL keeps memory it has
  freed, so this RAM figure stands above the one read inside.
* **This computer** (Linux, or the native mode): the whole machine.

Nothing here imports Qt. :meth:`ResourceMeter.read` takes some milliseconds
and is called on a worker thread.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import logging
import os
import re
import subprocess
import threading
import time

from foammesh.support import resource_budget

logger = logging.getLogger(__name__)

#: How often the inside reader answers, and the meters ask.
INTERVAL_SECONDS = 2.0
#: An inside reading older than this is no longer the present.
INSIDE_FRESH_SECONDS = 3 * INTERVAL_SECONDS
_VM_PROCESSES = ('vmmemwsl', 'vmmem')

#: Ends when its input closes (FoamMesh let it go, or is gone): ``read`` then
#: answers 1 at once, and more than 128 when only the two seconds ran out.
INSIDE_SCRIPT = (
    'while :; do read -r line < /proc/stat; echo "$line"; '
    'while read -r key value unit; do case $key in '
    'MemTotal:|MemAvailable:) echo "$key $value";; esac; '
    'done < /proc/meminfo; echo "cores $(nproc)"; echo end; '
    'read -r -t 2 stop; [ $? -gt 128 ] || exit 0; done')


@dataclass(frozen=True)
class Reading:
    """``source`` is ``wsl``, ``wsl_off`` or ``computer``; ``inside`` is True
    when WSL answered itself. A percentage that cannot be told yet (the first
    reading has no interval behind it) is None."""

    source: str
    cpu: float | None = None
    ram: float | None = None
    ram_used: int = 0
    ram_total: int = 0
    cores: int = 0
    inside: bool = False
    distribution: str = ''
    #: FoamMesh's own memory, and what this computer has free.
    process: int = 0
    free: int = 0
    #: The free RAM is below what the next load needs: the rule a load is
    #: refused by (``resource_budget``).
    short: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


def _percent(part: float, whole: float) -> float | None:
    if whole <= 0:
        return None
    return max(0.0, min(100.0, 100.0 * part / whole))


def parse_inside(lines) -> dict | None:
    """``{busy, total, ram_total, ram_available, cores}`` of one answer."""
    found: dict[str, int] = {}
    for line in lines:
        words = line.split()
        if not words:
            continue
        try:
            if words[0] == 'cpu':
                # user nice system idle iowait irq softirq steal; guest time
                # is already in user.
                ticks = [int(word) for word in words[1:9]]
                found['total'] = sum(ticks)
                found['busy'] = sum(ticks) - ticks[3] - ticks[4]
            elif words[0] == 'MemTotal:':
                found['ram_total'] = int(words[1]) * 1024
            elif words[0] == 'MemAvailable:':
                found['ram_available'] = int(words[1]) * 1024
            elif words[0] == 'cores':
                found['cores'] = int(words[1])
        except (IndexError, ValueError):
            return None
    return found if {'total', 'ram_total', 'ram_available'} <= set(found) \
        else None


class InsideReader:
    """The child that reads WSL from inside while a run goes."""

    def __init__(self, distribution: str, user: str, popen=None):
        argv = ['wsl.exe', '--distribution', distribution]
        if user:
            argv += ['--user', user]
        argv += ['--exec', 'bash', '-c', INSIDE_SCRIPT]
        self._latest: tuple[float, dict] | None = None
        self._before: dict | None = None
        self._cpu: float | None = None
        self._child = (popen or subprocess.Popen)(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding='utf-8',
            errors='replace',
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self._thread = threading.Thread(
            target=self._follow, name='foammesh-wsl-meter', daemon=True)
        self._thread.start()

    def _follow(self) -> None:
        held: list[str] = []
        try:
            for line in self._child.stdout:
                if line.strip() != 'end':
                    held.append(line)
                    continue
                answer, held = parse_inside(held), []
                if answer is None:
                    continue
                before, self._before = self._before, answer
                if before is not None:
                    self._cpu = _percent(answer['busy'] - before['busy'],
                                         answer['total'] - before['total'])
                self._latest = (time.monotonic(), answer)
        except (OSError, ValueError):                       # closed under it
            logger.debug('WSL meter ended', exc_info=True)

    def reading(self) -> tuple[float, dict] | None:
        """``(cpu percent, answer)`` while fresh; None before the second
        answer and when the child has gone quiet."""
        latest = self._latest
        if (latest is None or self._cpu is None
                or time.monotonic() - latest[0] > INSIDE_FRESH_SECONDS):
            return None
        return self._cpu, latest[1]

    def stop(self) -> None:
        """Close the child's input, which ends it at both ends; the Windows
        half is stopped as well if it has not gone in a moment."""
        child = self._child

        def finish():
            try:
                child.stdin.close()
            except (OSError, ValueError):
                pass
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
        threading.Thread(target=finish, name='foammesh-wsl-meter-end',
                         daemon=True).start()


def vm_process() -> tuple[float, int] | None:
    """``(CPU seconds used so far, working set)`` of the WSL VM's process, or
    None when there is none. Windows only, no administrator rights.

    One ``NtQuerySystemInformation`` snapshot through ctypes, which lets other
    threads run meanwhile; ``psutil`` opens every process for its name and
    holds them (Plan 39 VI14: 100 to 270 ms at a time).
    """
    if os.name != 'nt':
        return None
    import ctypes
    import struct
    size = 1 << 20
    query = ctypes.windll.ntdll.NtQuerySystemInformation
    for _ in range(6):
        buffer = ctypes.create_string_buffer(size)
        needed = ctypes.c_ulong(0)
        status = query(5, buffer, size, ctypes.byref(needed)) & 0xFFFFFFFF
        if status != 0xC0000004:                # STATUS_INFO_LENGTH_MISMATCH
            break
        size = max(size * 2, needed.value + (1 << 16))
    if status != 0:
        return None
    base, offset, found = ctypes.addressof(buffer), 0, {}
    while True:
        step, = struct.unpack_from('<I', buffer, offset)
        length, = struct.unpack_from('<H', buffer, offset + 56)
        address, = struct.unpack_from('<Q', buffer, offset + 64)
        if length and base <= address < base + size:
            start = address - base
            name = buffer[start:start + length].decode('utf-16-le', 'replace')
            name = name.lower().removesuffix('.exe')
            if name in _VM_PROCESSES:
                user, kernel = struct.unpack_from('<qq', buffer, offset + 40)
                working, = struct.unpack_from('<Q', buffer, offset + 144)
                found[name] = ((user + kernel) / 1e7, int(working))
        if not step:
            break
        offset += step
    return next((found[name] for name in _VM_PROCESSES if name in found), None)


def wslconfig_processors() -> int | None:
    """``processors=`` in the ``[wsl2]`` section of ``.wslconfig``."""
    path = os.path.join(os.environ.get('USERPROFILE')
                        or os.path.expanduser('~'), '.wslconfig')
    try:
        with open(path, encoding='utf-8', errors='replace') as handle:
            text = handle.read()
    except OSError:
        return None
    section = ''
    for line in text.splitlines():
        line = re.split('[#;]', line, maxsplit=1)[0].strip()
        if line.startswith('['):
            section = line.strip('[]').strip().lower()
            continue
        key, _, value = line.partition('=')
        if section == 'wsl2' and key.strip().lower() == 'processors':
            try:
                return max(1, int(value.strip()))
            except ValueError:
                return None
    return None


def wsl_share() -> tuple[int, int]:
    """``(cores, bytes)`` WSL is given: the last probe FoamMesh kept, else
    ``.wslconfig``, else WSL's own default (every core, half the RAM)."""
    from foammesh.core.execution.resources import meshing_host
    host = meshing_host()
    cores, memory = 0, 0
    if str(host.source).startswith('wsl'):
        cores = int(host.logical_cores or 0)
        memory = int(host.memory_total_bytes or 0)
    if not cores:
        cores = wslconfig_processors() or os.cpu_count() or 1
    if not memory:
        limit = resource_budget.wsl_vm_limit()
        memory = limit[0] if limit else 0
    return cores, memory


def _environment():
    from foammesh.core import solver_environment
    return solver_environment.resolve()


class ResourceMeter:
    """Takes the readings; holds what one needs from the one before."""

    def __init__(self, *, environment=None, vm=None, share=None, inside=None):
        self._environment = environment or _environment
        self._vm = vm or vm_process
        self._share = share or wsl_share
        self._newInside = inside or InsideReader
        self._inside = None
        self._insideOf: tuple | None = None
        self._lastVm: tuple[float, float] | None = None
        self._lock = threading.Lock()

    def read(self, running: bool = False) -> Reading:
        """One reading. *running*: a mesher of this FoamMesh runs now."""
        with self._lock:
            environment = self._environment()
            machine = self._machine()
            if environment.kind == 'native':
                self._letInsideGo()
                return self._computer(machine)
            self._followRun(running, environment)
            return self._wsl(environment.distribution, machine)

    def close(self) -> None:
        """Let WSL go; the next reading takes it up again if a run goes.
        Never waits: a reading under way holds the lock."""
        if self._inside is None and self._insideOf is None:
            return

        def work():
            with self._lock:
                self._letInsideGo()
        threading.Thread(target=work, name='foammesh-resource-meter-close',
                         daemon=True).start()

    # -- the parts ---------------------------------------------------------- #

    @staticmethod
    def _machine() -> dict:
        import psutil
        snap = resource_budget.quick_snapshot()
        return {'process': int(psutil.Process().memory_info().rss),
                'free': int(snap.available), 'short': snap.budget <= 0}

    @staticmethod
    def _computer(machine: dict) -> Reading:
        import psutil
        memory = psutil.virtual_memory()
        used = int(memory.total) - int(memory.available)
        return Reading('computer', float(psutil.cpu_percent(interval=None)),
                       _percent(used, memory.total), used, int(memory.total),
                       os.cpu_count() or 1, **machine)

    def _followRun(self, running: bool, environment) -> None:
        wanted = ((environment.distribution, environment.user)
                  if running else None)
        if wanted == self._insideOf:
            return
        self._letInsideGo()
        self._insideOf = wanted
        if wanted is not None:
            try:
                self._inside = self._newInside(*wanted)
            except OSError:
                logger.debug('no inside WSL reading', exc_info=True)

    def _letInsideGo(self) -> None:
        inside, self._inside, self._insideOf = self._inside, None, None
        if inside is not None:
            inside.stop()

    def _wsl(self, distribution: str, machine: dict) -> Reading:
        now, vm = time.monotonic(), self._vm()
        last, self._lastVm = self._lastVm, None if vm is None else (now, vm[0])
        told = self._inside.reading() if self._inside is not None else None
        if told is not None:
            cpu, answer = told
            used = answer['ram_total'] - answer['ram_available']
            return Reading('wsl', cpu, _percent(used, answer['ram_total']),
                           used, answer['ram_total'],
                           answer.get('cores') or 0, True, distribution,
                           **machine)
        if vm is None:
            return Reading('wsl_off', distribution=distribution, **machine)
        cores, memory = self._share()
        cpu = None
        if last is not None and now > last[0] and vm[0] >= last[1]:
            cpu = _percent(vm[0] - last[1], (now - last[0]) * cores)
        return Reading('wsl', cpu, _percent(vm[1], memory), vm[1], memory,
                       cores, False, distribution, **machine)
