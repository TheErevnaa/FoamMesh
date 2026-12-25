"""The mesh of the case while a gather has it out of ``reconstructPar``'s sight.

DP-70: a gather over a mesh that is there moves its points and leaves its
cells, so the mesh is moved aside until the gather has written the new one.
DP-7968: a reader that looked in between took the case for one without a mesh.
"""
from __future__ import annotations

from pathlib import Path

PARKED_ROOT_MESH = 'constant/polyMesh.before-gather'
_MESH_FILES = ('points', 'faces', 'owner', 'neighbour', 'boundary')


def _whole(folder: Path) -> bool:
    return all((folder / name).is_file() or (folder / f'{name}.gz').is_file()
               for name in _MESH_FILES)


def _paths(case_path) -> tuple[Path, Path]:
    case = Path(case_path)
    return case / 'constant' / 'polyMesh', case / PARKED_ROOT_MESH


def is_aside(case_path) -> bool:
    """Whether the mesh of the case is the one moved aside, not no mesh."""
    root, parked = _paths(case_path)
    return parked.is_dir() and not _whole(root)


def put_back(case_path, *, instead: bool = False) -> bool:
    """The mesh a gather that never ended moved aside is the case's again.

    For a case in which no program runs: one that ended between the move and
    the end of the gather left the case without a mesh, or with half of one.
    *instead*: the gather is known to have failed, so what it wrote is not a
    mesh, however whole its files look.
    """
    if not (is_aside(case_path)
            or instead and _whole(_paths(case_path)[1])):
        return False
    from foammesh.core.case.project_files import mesh_replacement
    with mesh_replacement(case_path):
        return _put_back(*_paths(case_path))


def _put_back(root: Path, parked: Path) -> bool:
    from foammesh.support.utils import rename_retrying, rmtree
    if _whole(parked):
        if root.is_dir():
            rmtree(root)
        rename_retrying(parked, root)
        return True
    # The move itself was cut short: part of it is still where it was.
    root.mkdir(parents=True, exist_ok=True)
    for entry in sorted(parked.iterdir()):
        rename_retrying(entry, root / entry.name)
    parked.rmdir()
    return True
