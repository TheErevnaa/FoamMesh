"""DP-8172. A place for an export in which its files fit.

Windows allows 259 characters in the path of a file. The Export page offered
``<project>/FoamMesh/exports/<case>-vN/<case>_openfoam``, with a long name of
the case in it four times, and refused it when Export was pressed.
"""
from __future__ import annotations

from pathlib import Path

from foammesh.support import long_paths

#: How far the files of an OpenFOAM case reach below its folder, without the
#: name of a region: ``/constant//polyMesh/cellZones.foammesh-original
#: .foammesh-partial`` while it is written.
_IN_CASE = 66
#: How far a file beside the export has more letters than its name:
#: ``.foammesh_handoff.json.tmp`` of an SU2 file.
_BESIDE = 27
#: ``_99`` where the name is taken.
_NUMBER = 3
#: A shorter piece of the name says nothing: a folder nearer the top of the
#: drive is offered instead.
_LEAST = 8


def _region_names(db) -> list[str]:
    if db is None:
        return []
    from foammesh.core.import_export.export_regions import export_regions
    try:
        regions = export_regions(db)
    except Exception:                                        # noqa: BLE001
        return []                       # the export says what is wrong
    if len(regions) < 2:
        return []
    return [str(region.value('name')) for region in regions.values()]


def letters_free(folder, *, tail: str = '', case: bool, db=None) -> int:
    """How many letters a name may have in *folder*: that of an OpenFOAM
    *case* folder that ends in *tail*, or that of a mesh file."""
    if case:
        below = _IN_CASE + max(
            (len(name) + 1 for name in _region_names(db)), default=0)
    else:
        below = _BESIDE
    return (long_paths.FILE_LIMIT - len(str(folder)) - 1 - len(tail)
            - _NUMBER - below)


def fitting(folders, stem: str, *, tail: str = '', case: bool = False,
            db=None) -> tuple[Path, str]:
    """The first of *folders* with room for the export, and *stem*, as short
    as it has to be there."""
    folders = [Path(one) for one in folders]
    if not long_paths.limited():
        return folders[0], stem
    rooms = [(letters_free(one, tail=tail, case=case, db=db), one)
             for one in folders]
    free, folder = next(
        (one for one in rooms if one[0] >= min(_LEAST, len(stem))),
        max(rooms, key=lambda one: one[0]))
    if len(stem) > free:
        stem = stem[:max(free, 1)].rstrip(' ._-') or 'case'
    return folder, stem


def folders_of(case) -> list[Path]:
    """Where the exports of a *case* with a project file may go: its exports
    folder, then the folders above it, then the person's own."""
    from foammesh.core.case import project as projects
    own = projects.exports_folder(case)
    if own is None:
        return [Path(case), Path.home()]
    return [own, own.parent, own.parent.parent, Path.home()]
