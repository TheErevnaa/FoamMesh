"""FoamMesh.

The package body does one thing, and it has to happen before anything else in
the process touches Qt: it names the Qt binding.

DP-358. `qasync` chooses a binding at import time, and with none already
chosen it tries `PyQt5`, `PyQt6`, `PySide2`, `PySide6` in that order and takes
the first that imports. On this machine -- an Anaconda base environment --
`PyQt5` imports, so a bare `import qasync` binds qasync's `QTimer`, `QThread`
and `QMutex` to Qt5 while the application's own widgets are PySide6's Qt6.
Nothing reports a mismatch. The two halves simply stop talking: a `QEventLoop`
built on the PySide6 `QApplication` never advances, because the thread that
must release its semaphore is a Qt5 thread belonging to a Qt5 application that
does not exist. The wait has no timeout, so the process hangs for ever.

`main.py` has pinned the binding since the Qt5/Qt6 crash it names, but a pin in
the launcher only protects the launcher. Every other way into this code --
the test suite, the strict-GUI scripts, an embedder importing
`foammesh.view.main_window` -- imported `qasync` through a module that had
never set the variable. Pinning here covers all of them, because importing any
`foammesh.*` module runs this file first.
"""
import os

# DP-7387. Keeps the environment as it was found, for the programs FoamMesh
# starts that are not part of it. Before the first change below.
from foammesh.support import start_environment as _start_environment  # noqa: E402,F401

os.environ.setdefault('QT_API', 'pyside6')
os.environ.setdefault('PYQTGRAPH_QT_LIB', 'PySide6')

# DP-8993. Both are read once, as numpy loads OpenBLAS. It sets 128 MB aside
# for each core: 4.1 GB on 32 cores. Four threads take 0.6 GB, and FoamMesh
# has no matrix product that is slower for it. The AVX2 kernels of OpenBLAS
# 0.3.34 end the program at a product of 170 x 170 (measured on a Ryzen 9950X
# with one and with four threads); those of Nehalem, for every 64-bit
# processor with SSE4.2, do not. A value the person has set stays.
os.environ.setdefault('OPENBLAS_NUM_THREADS', '4')
os.environ.setdefault('OPENBLAS_CORETYPE', 'Nehalem')

if os.environ['QT_API'] != 'pyside6':
    raise ImportError(
        'FoamMesh is a PySide6 (Qt6) application, but QT_API is set to '
        f'{os.environ["QT_API"]!r}. Qt-abstraction libraries — qasync and '
        'qtpy among them — would follow that setting and load a second Qt '
        'into this process. Unset QT_API, or set it to pyside6.')

# PySide6 6.11 and later (PyPI) link Windows' own icuuc.dll; in a conda or
# Pixi env a conda-forge icuuc.dll is found first and Qt fails to load. Load
# the system copy before anything imports Qt (support/win_icu.py).
from foammesh.support.win_icu import preload_windows_icu as _preload_windows_icu  # noqa: E402

_preload_windows_icu()
