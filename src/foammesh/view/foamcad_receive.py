"""Receiving a FoamCAD model (``.foamcad``) in the window.

Every door a ``.foamcad`` comes in by (File → Import, a drop on the window,
the Gmsh import panel, ``FoamMesh.exe --import <file>`` and a second process
forwarding the path to the running window) calls :func:`receive_foamcad`.
Loading the file is the apply (FoamCAD hand-off part 2, R3): no apply button,
no confirmation dialog and no review screen.

The load runs the facade operation ``geometry.import_foamcad``, the same one
the local API runs, so the window and the API cannot drift apart.
"""
from __future__ import annotations

from pathlib import Path


async def receive_foamcad(window, path, *, route: str | None = None) -> bool:
    """Load the ``.foamcad`` at *path* into *window*; True when it was applied.

    A new case named from the file is made for it, unless the open case was
    made from the same FoamCAD model (a re-import, R5). A refusal is shown to
    the person and leaves whatever was open as it was.
    """
    from foammesh.view import foamcad_load
    return await foamcad_load.load(window, Path(path), route=route)
