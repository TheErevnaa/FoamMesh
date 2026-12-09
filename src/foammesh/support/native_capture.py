#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Plan 35 CR0 step 2: native output lands in a file, not on a NUL handle.

The packaged build is ``console=False`` (``packaging/foammesh.spec``), so
``sys.stderr`` is ``None`` and everything written to the standard streams is
lost -- Python's and, more importantly, native code's. Reassigning
``sys.stderr`` catches Python writes only: a DLL writes through a C runtime
file descriptor, or a Win32 handle it looks up with ``GetStdHandle``.

:func:`install` therefore redirects the *operating-system* streams:

* it opens ``<log_dir>/native.<pid>.log``, unbuffered, never rotated while
  open (older files are pruned at the next start, keeping
  :data:`KEEP_NATIVE_LOGS`);
* ``os.dup2``s that descriptor onto fds 1 and 2 of Python's C runtime
  (``ucrtbase``), so ``printf``/``fprintf(stderr)`` from any DLL on the same
  runtime lands in the file;
* calls ``SetStdHandle(STD_OUTPUT_HANDLE / STD_ERROR_HANDLE)`` with the file's
  OS handle, so code that resolves the handle at write time lands there too;
* points ``sys.stdout``/``sys.stderr`` at a write-through text wrapper over
  the same descriptor.

The known gap, written down rather than hidden: a DLL linked against a
different C runtime has its own descriptor table, and a library that cached
the handle before this ran still writes to NUL. VTK's own output goes through
``vtkOutputWindow`` (``vtk.log``, see ``support.lifecycle``) and Qt's through
the message handler, so the gap is third-party C code only.

This module imports no Qt and no VTK. The PyInstaller runtime hook (CR10) and
``foammesh.main`` both call :func:`install`; the second call is a no-op.
"""
from __future__ import annotations

import io
import os
import sys
from pathlib import Path

NATIVE_PATTERN = 'native.{pid}.log'
KEEP_NATIVE_LOGS = 10

STD_OUTPUT_HANDLE = -11
STD_ERROR_HANDLE = -12

_state: dict = {'path': None, 'fd': None}


def default_log_directory() -> Path:
    """``~/.FoamMesh/logs``, the directory ``support.lifecycle`` also uses.

    Computed without the settings store so it is usable before anything else
    has been imported (the runtime hook runs before ``foammesh.app``).
    """
    return Path.home() / '.FoamMesh' / 'logs'


def installed_path() -> Path | None:
    """The native log this process writes to, once installed."""
    return _state['path']


def _prune(directory: Path, keep: int = KEEP_NATIVE_LOGS) -> None:
    """Keep the newest ``keep`` native logs; a file still open is skipped."""
    try:
        logs = sorted(directory.glob(NATIVE_PATTERN.format(pid='*')),
                      key=lambda path: path.stat().st_mtime, reverse=True)
    except OSError:
        return
    for stale in logs[keep:]:
        try:
            stale.unlink()
        except OSError:
            pass


def _set_std_handles(fd: int) -> None:
    if sys.platform != 'win32':
        return
    try:
        import ctypes
        import msvcrt

        handle = msvcrt.get_osfhandle(fd)
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.SetStdHandle.argtypes = (ctypes.c_uint32, ctypes.c_void_p)
        for which in (STD_OUTPUT_HANDLE, STD_ERROR_HANDLE):
            kernel32.SetStdHandle(ctypes.c_uint32(which & 0xFFFFFFFF), handle)
    except Exception:                                      # noqa: BLE001
        pass


def _redirect_legacy_crt(fd: int, shared=None) -> None:
    """Give ``msvcrt.dll``'s own fds 1/2 the file too.

    ``msvcrt.dll`` (the pre-UCRT runtime some third-party DLLs still link) has
    its own descriptor table, initialised from the standard handles when it
    loaded -- usually before this ran -- so ``dup2`` on Python's runtime never
    reaches it. Other runtimes (a static CRT inside a DLL) remain the
    documented gap.

    DP-6661. Both runtimes take the *same* OS handle from ``GetStdHandle``
    without duplicating it, so by the time this runs ``os.dup2`` has already
    closed the handle ``msvcrt``'s fd 1/2 still names (``shared``: the handles
    Python's fds 1/2 held before). Handing that stale fd to ``msvcrt._dup2``
    closed whatever owned the value by then -- measured: the duplicate of the
    file made one line earlier, so ``_dup2`` failed, fd 2 was left closed and
    nothing ``msvcrt`` wrote reached the log. Windows hands a freed handle
    value out again, so the stale value is filled with a duplicate of the file
    instead, which ``msvcrt``'s fd keeps for the life of the process. Nothing
    is closed that this did not make, and a value someone else owns again is
    left alone.
    """
    if sys.platform != 'win32':
        return
    try:
        import ctypes
        import msvcrt

        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.DuplicateHandle.argtypes = (
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32, ctypes.c_int,
            ctypes.c_uint32)
        kernel32.GetHandleInformation.argtypes = (
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32))
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        legacy = ctypes.CDLL('msvcrt')
        legacy._get_osfhandle.argtypes = (ctypes.c_int,)
        legacy._get_osfhandle.restype = ctypes.c_ssize_t
        legacy._open_osfhandle.argtypes = (ctypes.c_void_p, ctypes.c_int)
        process = kernel32.GetCurrentProcess()
        source = msvcrt.get_osfhandle(fd)
        shared = dict(shared or {})

        def duplicate():
            made = ctypes.c_void_p()
            if not kernel32.DuplicateHandle(
                    process, source, process, ctypes.byref(made), 0, False,
                    2):  # DUPLICATE_SAME_ACCESS
                return None
            return made.value

        def alive(handle) -> bool:
            flags = ctypes.c_uint32()
            return bool(kernel32.GetHandleInformation(
                ctypes.c_void_p(handle), ctypes.byref(flags)))

        for target in (1, 2):
            held = legacy._get_osfhandle(target)
            if held in (-1, -2):
                # No stream there (a console=False build): nothing to close.
                made = duplicate()
                if made is None:
                    continue
                legacy_fd = legacy._open_osfhandle(made, 0)
                if legacy_fd < 0:
                    kernel32.CloseHandle(made)
                elif legacy_fd != target:
                    legacy._dup2(legacy_fd, target)
                    legacy._close(legacy_fd)
                continue
            if held != shared.get(target) or alive(held):
                # Not the handle Python's runtime closed, or a value that is
                # owned again (Python's own fd 2, say): not ours to close.
                continue
            spare = []
            for _attempt in range(64):
                made = duplicate()
                if made is None or made == held:
                    break
                spare.append(made)
            for made in spare:
                kernel32.CloseHandle(made)
    except Exception:                                      # noqa: BLE001
        pass


def _std_handles_before() -> dict:
    """``{1: handle, 2: handle}`` Python's runtime holds before the redirect."""
    if sys.platform != 'win32':
        return {}
    try:
        import msvcrt
    except ImportError:                                  # pragma: no cover
        return {}
    handles = {}
    for target in (1, 2):
        try:
            handles[target] = msvcrt.get_osfhandle(target)
        except OSError:
            pass
    return handles


def install(log_dir: Path | None = None) -> None:
    """Send fds 1/2, the Win32 standard handles and ``sys.std*`` to a file.

    Idempotent, safe before Qt or VTK is imported, and never raises: a failure
    costs evidence, never a launch.
    """
    if _state['fd'] is not None:
        return
    try:
        directory = Path(log_dir) if log_dir else default_log_directory()
        directory.mkdir(parents=True, exist_ok=True)
        _prune(directory, KEEP_NATIVE_LOGS - 1)
        path = directory / NATIVE_PATTERN.format(pid=os.getpid())
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(
            os, 'O_BINARY', 0) | getattr(os, 'O_NOINHERIT', 0)
        fd = os.open(path, flags, 0o644)
    except OSError:
        return
    os.write(fd, f'--- native output of pid={os.getpid()} ---\n'.encode())
    shared = _std_handles_before()
    for target in (1, 2):
        try:
            os.dup2(fd, target)
        except OSError:
            pass
    _set_std_handles(fd)
    _redirect_legacy_crt(fd, shared)
    _state['path'] = path
    _state['fd'] = fd
    for name, target in (('stdout', 1), ('stderr', 2)):
        try:
            stream = io.TextIOWrapper(
                io.FileIO(target, 'w', closefd=False), encoding='utf-8',
                errors='backslashreplace', write_through=True)
            setattr(sys, name, stream)
        except (OSError, ValueError):
            pass
