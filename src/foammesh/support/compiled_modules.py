"""DP-7908. A compiled module that takes the interpreter while Windows loads it.

Windows holds one lock for the whole program, the loader lock, while it runs
the start-up code of a DLL; no thread can start or end meanwhile. Python gives
the interpreter (the GIL) up while it loads a compiled module, so that other
threads go on. ``matplotlib.ft2font`` asks for the interpreter back in its
start-up code: the thread that loads it then waits for the GIL with the loader
lock held.

MEASURED 24 December 2026, native stacks of 8 windows that never came up (about
1 start in 25, ten at a time): the import warm-up stood there, while the GUI
thread was in the first paint of the 3D view. VTK keeps the GIL while it draws,
and the graphics driver was waiting for its own threads to start, which waits
for the loader lock. Neither could go on.

So such a module's DLL is loaded with the GIL kept from beginning to end: its
start-up code finds it already held, and nothing waits for the GIL behind the
loader lock. Python's own load afterwards finds the DLL there.
"""
from __future__ import annotations

import ctypes
import sys
from importlib.machinery import ExtensionFileLoader

#: Found by trying every compiled module the program loads; the test of
#: DP-7908 tries them all again.
TAKES_THE_INTERPRETER = frozenset({'matplotlib.ft2font'})

#: What Python itself gives LoadLibraryExW for a compiled module: its own
#: folder and the default ones.
_SEARCH = 0x0100 | 0x1000

_python_loads = None


def _load_with_the_interpreter_kept(path: str) -> None:
    kernel32 = ctypes.PyDLL('kernel32')                  # keeps the GIL
    load = kernel32.LoadLibraryExW
    load.argtypes = (ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_uint32)
    load.restype = ctypes.c_void_p
    # Kept for good, as Python keeps every compiled module. A load that fails
    # is tried again by Python, which says why.
    load(path, None, _SEARCH)


def _create_module(self, spec):
    if spec.name in TAKES_THE_INTERPRETER and spec.origin:
        _load_with_the_interpreter_kept(spec.origin)
    return _python_loads(self, spec)


def install() -> None:
    """Load the modules above this way, on whatever thread; once per process."""
    global _python_loads
    if _python_loads is None and sys.platform == 'win32':
        _python_loads = ExtensionFileLoader.create_module
        ExtensionFileLoader.create_module = _create_module
