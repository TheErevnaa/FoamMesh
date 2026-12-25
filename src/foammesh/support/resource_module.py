"""A script of the resource tree loaded as a module, once per process.

DP-8048. The runner's files are asked by the application as well, from the GUI
thread and from workers. A module has to be registered before it is executed (a
dataclass resolves its annotations through ``sys.modules``), so a second thread
could find it half made. Here it waits until the first has run the file.
"""
from __future__ import annotations

import importlib.util
import sys
import threading
from pathlib import Path

_LOCK = threading.RLock()
#: The names being executed; each is in here before it is in ``sys.modules``.
_making: set[str] = set()


def load(name: str, file: str):
    """The module *name*, made from the resource *file* the first time."""
    module = sys.modules.get(name)
    if module is not None and name not in _making:
        return module
    with _LOCK:
        module = sys.modules.get(name)
        if module is not None:
            return module
        from resources import resource

        spec = importlib.util.spec_from_file_location(
            name, Path(resource.file(file)).resolve())
        module = importlib.util.module_from_spec(spec)
        _making.add(name)
        try:
            sys.modules[name] = module
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(name, None)
            raise
        finally:
            _making.discard(name)
        return module
