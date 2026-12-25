"""DP-7065. The surface wrap runs in a child process, not on a worker thread.

MEASURED on ERE-2 (Plan 59 r3, slot 3 watchdog log, 2026-12-17 00:44-04:02):
the window froze twelve times for 14-23 minutes while a wrap preview ran on
``foammesh-worker-2``. The shipped VTK (9.6.2, the PyPI wheel) keeps the GIL
for the whole of a filter's ``Update()``: on ERE-5 an 8.0 s
``vtkImageThresholdConnectivity.Update`` held another Python thread for
8.02 s. So a VTK pipeline run "off the GUI thread" still stopped the GUI
thread for as long as it ran.

The child has a GIL of its own. :func:`wrap_apart` is :func:`.wrap.wrap` with
the same arguments, the same ``(polydata, report)`` answer and the same
``WrapError`` codes, messages and details:

* the surface goes to the child as a ``.vtp`` file (lossless), the arguments
  and the report as pickles in a private scratch folder;
* the child names each stage it passes, so a cancel says where it stopped;
* Cancel asks the child to stop at its next stage; one that does not answer
  within ``CANCEL_GRACE_SECONDS`` (a VTK filter never yields) is killed by
  its pid;
* the child is in a Windows Job Object that kills it when the parent's
  handle closes -- so when the window exits, or is killed and runs no
  cleanup. (A thread in the child cannot do that: VTK holds the child's GIL
  too.) The parent also kills every child still running when it exits, and
  the child ends itself between stages once its stdin closes.

The packaged build has no ``-m``: there the child is ``FoamMesh.exe
--wrap-worker <folder>`` (``main._subprocess_role``), as the intersection
check's is (DP-6654).
"""
from __future__ import annotations

import atexit
import os
import pickle
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from .wrap import WrapError

#: How long a cancelled child has to stop at its next stage before it is
#: killed.
CANCEL_GRACE_SECONDS = 2.0
#: How often the parent looks at the child, the cancel flag and the stage.
POLL_SECONDS = 0.05

INPUT = 'input.vtp'
ARGUMENTS = 'arguments.pickle'
OUTPUT = 'output.vtp'
REPORT = 'report.pickle'
FAILURE = 'failure.pickle'
STAGE = 'stage.txt'
CANCEL = 'cancel'

_children: dict[int, subprocess.Popen] = {}
_children_lock = threading.Lock()


def worker_command(folder) -> list[str]:
    """How this build starts the wrap child for *folder*."""
    if getattr(sys, 'frozen', False):
        return [sys.executable, '--wrap-worker', str(folder)]
    return [sys.executable, '-m', 'foammesh.core.geometry._wrap_worker',
            str(folder)]


def running_children() -> tuple[int, ...]:
    """The pids of the wrap children this process has running."""
    with _children_lock:
        return tuple(pid for pid, child in _children.items()
                     if child.poll() is None)


def _kill(child: subprocess.Popen) -> None:
    """Stop *child*, by its own process handle (its pid), and reap it."""
    if child.poll() is None:
        try:
            child.kill()
        except OSError:
            pass
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


@atexit.register
def _kill_children_at_exit() -> None:
    with _children_lock:
        children = list(_children.values())
        _children.clear()
    for child in children:
        _kill(child)


def _bind_to_parent(pid: int):
    """A Job Object that ends *pid* when this process's handle closes."""
    from foammesh.support import resource_budget

    if not resource_budget.job_objects_supported():
        return None
    try:
        job = resource_budget.JobObject(0)
    except resource_budget.JobObjectError:
        return None
    try:
        job.assign(pid)
    except resource_budget.JobObjectError:
        job.close()
        return None
    return job


def _environment() -> dict:
    # A fresh interpreter does not inherit the parent's runtime sys.path
    # (the same reason as the intersection child's, DP-6654).
    environment = dict(os.environ)
    if not getattr(sys, 'frozen', False):
        package_root = str(Path(__file__).resolve().parents[2].parent)
        existing = environment.get('PYTHONPATH', '')
        environment['PYTHONPATH'] = (
            f'{package_root}{os.pathsep}{existing}' if existing
            else package_root)
    return environment


def _write_input(polydata, path: Path) -> None:
    from vtkmodules.vtkIOXML import vtkXMLPolyDataWriter

    writer = vtkXMLPolyDataWriter()
    writer.SetFileName(str(path))
    writer.SetInputData(polydata)
    writer.SetDataModeToBinary()
    if not writer.Write():
        raise OSError(f'could not write the surface for the wrap to {path}')


def _read_output(path: Path):
    from vtkmodules.vtkCommonDataModel import vtkPolyData
    from vtkmodules.vtkIOXML import vtkXMLPolyDataReader

    reader = vtkXMLPolyDataReader()
    reader.SetFileName(str(path))
    reader.Update()
    output = vtkPolyData()
    output.ShallowCopy(reader.GetOutput())
    return output


def _stage(folder: Path) -> str:
    try:
        return (folder / STAGE).read_text(encoding='utf-8').strip() or 'start'
    except OSError:
        return 'start'


def _raise_failure(failure: dict) -> None:
    if failure.get('kind') == 'wrap_error':
        raise WrapError(failure['code'], failure['message'],
                        details=failure.get('details') or {})
    kind = {'ValueError': ValueError, 'MemoryError': MemoryError,
            'TypeError': TypeError, 'KeyError': KeyError,
            'OSError': OSError}.get(failure.get('type'), RuntimeError)
    raise kind(failure.get('message') or failure.get('type') or 'wrap failed')


def wrap_apart(polydata, *, cancelled=None, **parameters):
    """:func:`.wrap.wrap` in a child process; the same answer and errors."""
    from foammesh.support import temp_folders

    with tempfile.TemporaryDirectory(
            prefix='wrap-', dir=temp_folders.session_folder()) as scratch:
        folder = Path(scratch)
        _write_input(polydata, folder / INPUT)
        with open(folder / ARGUMENTS, 'wb') as stream:
            pickle.dump(dict(parameters), stream)
        child = subprocess.Popen(
            worker_command(folder), env=_environment(),
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            # Plan 45: no console window from a console-less build.
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        with _children_lock:
            _children[child.pid] = child
        job = _bind_to_parent(child.pid)
        stderr = []
        reader = threading.Thread(
            target=lambda: stderr.append(child.stderr.read() or b''),
            name='foammesh-wrap-stderr', daemon=True)
        reader.start()
        try:
            asked_at = None
            while child.poll() is None:
                if asked_at is None and cancelled is not None and cancelled():
                    (folder / CANCEL).touch()
                    asked_at = time.monotonic()
                if asked_at is not None and (
                        time.monotonic() - asked_at > CANCEL_GRACE_SECONDS):
                    stage = _stage(folder)
                    _kill(child)
                    raise WrapError('operation_cancelled',
                                    f'wrap cancelled after {stage}',
                                    details={'stage': stage})
                time.sleep(POLL_SECONDS)
        except BaseException:
            _kill(child)
            raise
        finally:
            with _children_lock:
                _children.pop(child.pid, None)
            try:
                child.stdin.close()
            except OSError:
                pass
            reader.join(timeout=5)
            if job is not None:
                job.close()
        if (folder / FAILURE).is_file():
            with open(folder / FAILURE, 'rb') as stream:
                _raise_failure(pickle.load(stream))
        if not (folder / REPORT).is_file() or not (folder / OUTPUT).is_file():
            detail = b''.join(stderr).decode('utf-8', 'replace').strip()
            raise RuntimeError(
                f'the wrap process ended (exit {child.returncode}) without '
                'an answer' + (f': {detail.splitlines()[-1][:300]}'
                               if detail else ''))
        with open(folder / REPORT, 'rb') as stream:
            report = pickle.load(stream)
        return _read_output(folder / OUTPUT), report
