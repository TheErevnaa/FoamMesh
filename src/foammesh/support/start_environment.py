"""The environment another program is started with (DP-7387).

FoamMesh sets variables for itself (``QT_API``, ``LC_NUMERIC``, the interface
scale, the graphics choice), and the packaged build adds its own Qt and DLL
folders. A program FoamMesh starts is not part of FoamMesh: with those it
could load FoamMesh's Qt, or run at FoamMesh's scale. It gets the environment
FoamMesh itself was started with.

``foammesh/__init__.py`` imports this module before it sets anything. In the
packaged build that is before the bundle's Qt hook too, because FoamMesh's
own start-up hook (``packaging/pyi_rth_foammesh_diagnostics.py``) runs first
and imports ``foammesh``.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
import sys

#: The variables of this process before FoamMesh changed any of them.
STARTED_WITH = dict(os.environ)


def for_another_program(started_with=None, *, without=(), bundle=None) -> dict:
    """The environment to start a program with that is not part of FoamMesh.

    What the packaged build's starter added is left out: its ``_PYI_…`` and
    ``_MEI…`` variables, and any value or ``PATH`` entry inside its own
    folder *bundle*. *without* names variables that were meant for FoamMesh
    only. Everything else is the person's own and stays."""
    held = dict(STARTED_WITH if started_with is None else started_with)
    bundle = getattr(sys, '_MEIPASS', None) if bundle is None else bundle
    if bundle is None:
        bundle = ''
    dropped = {name.upper() for name in without}
    result = {}
    for name, value in held.items():
        if name.upper() in dropped or name.upper().startswith(
                ('_PYI_', '_MEI')):
            continue
        if bundle and _inside(bundle, value):
            parts = [part for part in value.split(os.pathsep)
                     if part and not _inside(bundle, part)]
            if not parts:
                continue
            value = os.pathsep.join(parts)
        result[name] = value
    # The packaged build on Linux keeps the person's own value here.
    if bundle and 'LD_LIBRARY_PATH_ORIG' in result:
        result['LD_LIBRARY_PATH'] = result.pop('LD_LIBRARY_PATH_ORIG')
    return result


def _inside(bundle: str, value: str) -> bool:
    return os.path.normcase(str(bundle)) in os.path.normcase(value)


@contextmanager
def own_dll_folder_aside():
    """While a program is started, take back the DLL folder the packaged
    build set for itself: Windows hands it on to every child process."""
    if sys.platform != 'win32':
        yield
        return
    import ctypes
    kernel32 = ctypes.windll.kernel32
    size = kernel32.GetDllDirectoryW(0, None)
    if size <= 1:
        yield
        return
    held = ctypes.create_unicode_buffer(size)
    kernel32.GetDllDirectoryW(size, held)
    kernel32.SetDllDirectoryW(None)
    try:
        yield
    finally:
        kernel32.SetDllDirectoryW(held.value)
