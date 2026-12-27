"""The mesh of a snappyHexMesh run that also writes debugging files.

DP-9145, DP-9266. snappyHexMesh writes its mesh to ``constant/polyMesh`` only
while its clock stands at the start, and every entry of ``debugFlags`` moves
the clock on: the result is then in the last time folder, and ``constant``
still holds the mesh the run began with. MEASURED on a sphere in a box of
1,000 cells: with any one of the five flags the refined mesh (1,904 cells) was
in ``10/polyMesh``; the ``writeFlags`` alone leave it in ``constant``.

So the result is copied to where it belongs, in the case or in every part of a
parallel run, and the time folders the run made go to
``foammesh/mesher-debug/<step>``. In the case they would be read as later
meshes: checkMesh and reconstructPar take every time folder they find.
"""
from __future__ import annotations

import shutil
from pathlib import Path

from foammesh.support.utils import (
    rename_retrying, replace_retrying, rmtree, unlink_retrying)

#: Where the time folders of a debugged step are kept, in the case.
FOLDER = Path('foammesh') / 'mesher-debug'
_BESIDE = '.foammesh-result'


def _roots(case: Path, decomposed: bool) -> list[Path]:
    return sorted(case.glob('processor[0-9]*')) if decomposed else [case]


def _places(case: Path, decomposed: bool) -> list[Path]:
    """Where a run makes time folders. MEASURED on 4 cores: beside those of
    the parts the case itself gets each of them, with the one file the parts
    share (``polyMesh/level0Edge``)."""
    return [*_roots(case, decomposed), *([case] if decomposed else ())]


def _times(root: Path) -> dict[float, Path]:
    """The time folders of *root* after the start."""
    found = {}
    for folder in root.iterdir() if root.is_dir() else ():
        if not folder.name[:1].isdigit():
            continue
        try:
            time = float(folder.name)
        except ValueError:
            continue
        if time > 0 and folder.is_dir():
            found[time] = folder
    return found


def _mark(folder: Path) -> tuple:
    return tuple(sorted(
        (path.relative_to(folder).as_posix(), path.stat().st_size,
         path.stat().st_mtime_ns)
        for path in folder.rglob('*') if path.is_file()))


def standing(case_path, *, decomposed: bool = False) -> dict[Path, tuple]:
    """The time folders there are before the run, and what they hold."""
    return {folder: _mark(folder)
            for root in _places(Path(case_path), decomposed)
            for folder in _times(root).values()}


def _put_file(path: Path, place: Path) -> None:
    """*path* as *place*, whole or not at all."""
    place.parent.mkdir(parents=True, exist_ok=True)
    beside = place.with_name(place.name + _BESIDE)
    shutil.copyfile(path, beside)
    replace_retrying(beside, place)
    # The same file of the mesh before, packed or not.
    other = (place.with_suffix('') if place.suffix == '.gz'
             else place.with_name(place.name + '.gz'))
    if other.is_file():
        unlink_retrying(other)


def _put(source: Path, target: Path) -> None:
    for path in sorted(source.rglob('*')):
        if path.is_file():
            _put_file(path, target / path.relative_to(source))


def _written(case: Path, before: dict[Path, tuple],
             decomposed: bool) -> dict[Path, dict[float, Path]]:
    return {root: {time: folder for time, folder in _times(root).items()
                   if before.get(folder) != _mark(folder)}
            for root in _places(case, decomposed)}


def take_result(case_path, before: dict[Path, tuple], *,
                decomposed: bool = False) -> bool:
    """Copy the mesh of a run that ended well into ``constant/polyMesh``;
    whether it had written it to a time folder. *before* is what
    :func:`standing` said when the run began."""
    from foammesh.core.case.model import is_whole_poly_mesh

    case = Path(case_path)
    written = _written(case, before, decomposed)
    shared = written.pop(case, {}) if decomposed else {}
    if not any(written.values()):
        return False
    # The parts of one mesh have it in the same time folder.
    last = max(set.intersection(*(
        {time for time, folder in times.items()
         if (folder / 'polyMesh').is_dir()
         and is_whole_poly_mesh(folder / 'polyMesh')}
        for times in written.values())), default=None)
    if last is None:
        return False
    for root, times in written.items():
        source, mesh = times[last] / 'polyMesh', root / 'constant' / 'polyMesh'
        _put(source, mesh)
        # The mesh the run began with may have had files this one lacks.
        for path in sorted(mesh.rglob('*')):
            if path.is_file() and not (
                    source / path.relative_to(mesh)).is_file():
                unlink_retrying(path)
        # The fields of a run that writes no debugging files are in 0.
        for path in sorted(times[last].iterdir()):
            if path.is_file():
                _put_file(path, root / '0' / path.name)
    if last in shared:
        _put(shared[last] / 'polyMesh', case / 'constant' / 'polyMesh')
    return True


def put_away(case_path, step: str, before: dict[Path, tuple], *,
             decomposed: bool = False) -> Path | None:
    """Move the time folders the run made out of the case, however it ended;
    the folder they are in now, or ``None`` when there were none."""
    case = Path(case_path)
    written = _written(case, before, decomposed)
    if not any(written.values()):
        return None
    kept = case / FOLDER / step
    if kept.exists():
        rmtree(kept, ignore_errors=True)
    for root, times in written.items():
        target = kept if root == case else kept / root.name
        target.mkdir(parents=True, exist_ok=True)
        for folder in times.values():
            rename_retrying(folder, target / folder.name)
    control = case / 'system' / 'controlDict'
    if control.is_file():       # so that ParaView opens the folder as a case
        (kept / 'system').mkdir(exist_ok=True)
        shutil.copyfile(control, kept / 'system' / 'controlDict')
        (kept / f'{step}.foam').write_text('', encoding='utf-8')
    return kept
