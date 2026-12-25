"""The temporary folders older versions of FoamMesh left behind.

DP-7779. Before DP-7664 every part of the program made folders of its own
straight in the system's temporary folder, and a program that was ended left
them there; over 2,000 of them were found on one machine. This removes them
at start. A folder goes only when all of this is certain:

* **It is FoamMesh's.** Its name is one FoamMesh gave (:data:`KINDS`), whole:
  the kind and what the system or the program put behind it.
* **It holds no one's work.** Every file in it is one FoamMesh writes into a
  folder of that kind for itself. One other file, one link, and it stays. A
  kind that can hold a mesh or a project (``foammesh-scratch``,
  ``foammesh-fluent-…``) is not in the list at all.
* **No program uses it.** A folder named by a process goes when that process
  is gone. For the others the maker is not known: nothing in them was touched
  for :data:`QUIET_SECONDS`, and no Python or FoamMesh program that runs now
  was there when they were last touched.

The files are deleted by name and the folders only when empty, so a file that
appears meanwhile keeps its folder.
"""
from __future__ import annotations

import logging
import os
import re
import stat
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)

QUIET_SECONDS = 24 * 3600

#: What ``tempfile.mkdtemp`` puts behind a prefix.
_MADE = r'[a-z0-9_]{8}'
#: ``name -> files FoamMesh writes there``; group 1 is the process, if named.
KINDS = tuple((re.compile(name + r'\Z'), frozenset(files)) for name, files in (
    (r'foammesh-gmsh-idle-(\d+)', ('foammesh/gmsh/script.calls.jsonl',)),
    (r'foammesh-picks-' + _MADE, ('geometry.vtp', 'reference.vtp')),
    (r'foammesh-entities-' + _MADE, ('geometry.vtp', 'reference.vtp')),
    (r'foammesh-display-' + _MADE, ('geometry.vtp', 'reference.vtp')),
    (r'gm12q' + _MADE, ('job.json', 'quality.json', 'quality.npz')),
    (r'gm12d' + _MADE, ('job.json', 'deviation.json', 'deviation.npz')),
    (r'foammesh-worker-' + _MADE, ('args.json', 'result.json', 'worker.log')),
    (r'foammesh-deviation-' + _MADE, ('inputs.npz',)),
    (r'foammesh-cad-' + _MADE, ('shape.brep', 'tessellation.vtp')),
    (r'foammesh-intersect-' + _MADE, ('left.vtp', 'right.vtp', 'result.json')),
    (r'foammesh-wrap-' + _MADE, (
        'input.vtp', 'arguments.pickle', 'output.vtp', 'report.pickle',
        'failure.pickle', 'stage.txt', 'cancel')),
))
#: The most files looked at in one folder: none of these holds as many.
_MOST = 32


def _kind(name: str):
    for pattern, files in KINDS:
        match = pattern.match(name)
        if match:
            return files, (int(match[1]) if pattern.groups else None)
    return None


def _facts(path):
    return os.lstat(path)


def _plain(entry_stat) -> bool:
    """Not a link, a junction or anything else that leads elsewhere."""
    if stat.S_ISLNK(entry_stat.st_mode):
        return False
    return not getattr(entry_stat, 'st_file_attributes', 0) & getattr(
        stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)


def _holds(folder: Path, allowed):
    """``(files, folders, last touched)`` of *folder*, or ``None`` when it
    holds anything but the *allowed* files."""
    top = _facts(folder)
    if not stat.S_ISDIR(top.st_mode) or not _plain(top):
        return None
    files, folders = [], [folder]
    touched = max(top.st_mtime, top.st_ctime)
    for here in folders:                          # grows as folders are found
        with os.scandir(here) as entries:
            for entry in entries:
                facts = _facts(entry.path)
                name = Path(entry.path).relative_to(folder).as_posix()
                if not _plain(facts) or len(files) + len(folders) > _MOST:
                    return None
                touched = max(touched, facts.st_mtime, facts.st_ctime)
                if stat.S_ISDIR(facts.st_mode):
                    if not any(file.startswith(name + '/') for file in allowed):
                        return None
                    folders.append(Path(entry.path))
                elif stat.S_ISREG(facts.st_mode) and name in allowed:
                    files.append(Path(entry.path))
                else:
                    return None
    return files, folders, touched


def _programs() -> list[tuple[int, str, float]]:
    """``(process id, what it is called, start)`` of all that runs; a program
    that does not tell its start is taken to have run always."""
    import psutil

    found = []
    for process in psutil.process_iter(('pid', 'name', 'exe', 'cmdline',
                                        'create_time')):
        facts = process.info
        called = ' '.join([facts['name'] or '?', facts['exe'] or '',
                           *(facts['cmdline'] or ())]).lower()
        found.append((facts['pid'], called, facts['create_time'] or 0.0))
    return found


def _may_be_foammesh(called: str) -> bool:
    return 'python' in called or 'foammesh' in called or called.startswith('?')


def _in_use(owner: int | None, touched: float, now: float, programs) -> bool:
    if owner is not None:
        # The id may have been given out again since: a program that started
        # after the folder was last touched did not make it.
        return any(pid == owner and started <= touched + 1
                   for pid, _called, started in programs)
    return touched > now - QUIET_SECONDS or any(
        started <= touched + 1 for _pid, called, started in programs
        if _may_be_foammesh(called))


def sweep(folder=None) -> list[Path]:
    """Remove what is certainly left over; returns the folders removed."""
    base = Path(folder or tempfile.gettempdir())
    removed: list[Path] = []
    try:
        named = [(name, kind) for name in os.listdir(base)
                 if (kind := _kind(name))]
        programs = _programs() if named else []
    except Exception:                            # noqa: BLE001 - cannot tell
        logger.debug('the older temporary folders stay', exc_info=True)
        return removed
    now = time.time()
    for name, (allowed, owner) in named:
        left = base / name
        try:
            held = _holds(left, allowed)
            if held is None or _in_use(owner, held[2], now, programs):
                continue
            for file in held[0]:
                file.unlink()
            for inner in reversed(held[1]):
                inner.rmdir()
        except OSError:
            continue                             # in use after all, or refused
        removed.append(left)
    if removed:
        logger.info('removed %d temporary folders older versions left',
                    len(removed))
    return removed
