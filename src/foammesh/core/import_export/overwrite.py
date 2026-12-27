"""Replacing an export that is already on disk, and nothing else (DP-680).

An export refuses a destination that exists (DP-562), and the Export page
offers the next free name, so there was no way to write a mesh where the last
one went. ``replacing`` is the one way this product overwrites an export.

It touches exactly one path, the target:

* the target must be what an export of that kind writes and must hold a mesh
  -- an OpenFOAM case folder with a ``polyMesh`` in it, or an ``.su2`` file
  with an SU2 header. Any other folder or file is refused, not emptied;
* the target may not be the meshing case, a folder holding it, or one of
  that case's own OpenFOAM directories;
* the old target is renamed aside, beside itself, before the export runs. If
  the export fails, whatever it left at the target is removed and the old
  target is renamed back; only after it succeeds is the old one deleted.

DP-7503. An exported case folder is where a person sets up and runs the
solver, so in a folder only the mesh and FoamMesh's own files are replaced
(:data:`_OWN_FILES`, and every ``polyMesh``: also the copies ``decomposePar``
put in the processor folders and a moving mesh left in time folders, which a
solver would read instead of the new mesh). Fields, time folders, dictionaries
and any other file are moved into the new case, and win over what the export
writes under the same name.

DP-8889. A dictionary of a step in making the mesh is dropped only when it is
still what FoamMesh wrote: the hand-off file has its checksum. Any other one
is the person's.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re

from foammesh.core.quantities import names_text
from foammesh.support import long_paths
from foammesh.support.openfoam.polymesh import isPolyMesh
from foammesh.support.utils import (
    delete_whole, put_back_retrying, replace_retrying)

FOLDER = 'folder'
SU2 = 'su2'

_MESH_FOLDER = 'polyMesh'
#: What an export writes into the case beside the mesh: it describes the mesh
#: in the folder or was a step in making it.
_OWN_FILES = re.compile(
    r'case\.foam|constant/(foammesh_handoff\.json|regionProperties'
    r'|cellToRegion)'
    # DP-9412. The log of the run that wrote the mesh before.
    r'|foammesh/logs/(jobs\.jsonl|[^/]+\.log)')
#: The dictionaries of the steps an export runs. A person may keep their own
#: under the same names.
_OWN_DICTIONARIES = re.compile(
    r'system/([^/]+/)?((createZones|createBaffles|createNonConformalCouples'
    r'|extrudeMesh|collapse)Dict|createZonesDict\.zoneInterfaces)')
_TIME = re.compile(r'^\d+(\.\d+)?([eE][-+]?\d+)?$')
_PROCESSOR = re.compile(r'^processors?\d')

#: The directories an OpenFOAM case keeps at its own root. A target with one
#: of these names inside the meshing case is that case's own data.
_CASE_OWN = re.compile(r'^(constant|system|foammesh|case|processor\d+|\d+(\.\d+)?)$')


class OverwriteRefused(ValueError):
    """The target is not an export this product may replace."""


def in_use(target) -> PermissionError:
    """DP-7503. What is said of a file or folder an export may not replace;
    it read "[WinError 5] Access is denied" and two paths."""
    return PermissionError(
        f'{target} cannot be replaced: it, or a file in it, is open in '
        'another program or may not be changed. Close it there and export '
        'again. Nothing was exported or changed.')


def write_protected(target) -> Path | None:
    """DP-9220. The file at *target*, or of the mesh in the case there, that
    is marked read-only; None when there is none."""
    target = Path(target)
    if target.is_file():
        return None if os.access(target, os.W_OK) else target
    if not target.is_dir():
        return None
    for pattern in ('constant/polyMesh/*', 'constant/*/polyMesh/*'):
        for path in target.glob(pattern):
            if path.is_file() and not os.access(path, os.W_OK):
                return path
    return None


def protected_sentence(path) -> str:
    return (f'{path} is write-protected, so it is not replaced. Remove the '
            'protection or choose another name. Nothing was exported or '
            'changed.')


def is_free(target, kind: str = FOLDER) -> bool:
    """DP-8755. Whether an export of *kind* may be written at *target* as it
    is: nothing is there, or, for a case folder, an empty folder."""
    target = Path(target)
    if not os.path.lexists(target):
        return True
    return (kind == FOLDER and target.is_dir() and not target.is_symlink()
            and not any(target.iterdir()))


def holds_mesh(target, kind: str) -> bool:
    """Whether *target* is an export of *kind* with a mesh in it."""
    target = Path(target)
    if target.is_symlink():
        return False
    if kind == SU2:
        if not target.is_file() or target.suffix.lower() != '.su2':
            return False
        try:
            with target.open('rb') as handle:
                head = handle.read(4096)
        except OSError:
            return False
        return b'NDIME' in head
    if kind == FOLDER:
        if not target.is_dir():
            return False
        roots = [target, *sorted(target.glob('processor[0-9]*'))]
        for root in roots:
            constant = root / 'constant'
            if isPolyMesh(constant / 'polyMesh'):
                return True
            if constant.is_dir() and any(
                    isPolyMesh(region / 'polyMesh')
                    for region in constant.iterdir() if region.is_dir()):
                return True
        return False
    raise ValueError(f'unknown export kind {kind!r}')


def _require_replaceable(target: Path, kind: str, protected) -> None:
    resolved = target.resolve()
    for case in protected:
        case = Path(case).resolve()
        if resolved == case or case.is_relative_to(resolved):
            raise OverwriteRefused(
                f'{target} holds the case being meshed; it is not replaced.')
        if resolved.parent in (case, case / 'case') and _CASE_OWN.match(
                resolved.name):
            raise OverwriteRefused(
                f'{target} is part of the case being meshed; it is not '
                f'replaced.')
    if not holds_mesh(target, kind):
        what = {SU2: 'an SU2 mesh file'}.get(
            kind, 'an OpenFOAM case with a mesh')
        raise OverwriteRefused(
            f'{target} exists and is not {what}; it is not replaced. '
            f'Choose a new name; nothing has been exported.')
    held = write_protected(target)                           # DP-9220
    if held is not None:
        raise OverwriteRefused(protected_sentence(held))


#: The refusal alone, for a caller that makes the new case first and calls
#: :func:`replacing` when it is whole (DP-7971).
require_replaceable = _require_replaceable


def kept_data(target) -> dict:
    """What the person has in the exported case at *target* (DP-7503).

    ``results`` names the time folders after 0, of a decomposed case too;
    ``start`` says whether ``0`` holds a field; ``decomposed`` whether there
    are processor folders.
    """
    target = Path(target)
    times, start, decomposed = set(), False, False
    for folder in target.iterdir() if target.is_dir() else ():
        if not folder.is_dir():
            continue
        if _PROCESSOR.match(folder.name):
            decomposed = True
            times.update(name for name in os.listdir(folder)
                         if _TIME.match(name))
        elif _TIME.match(folder.name):
            times.add(folder.name)
            if float(folder.name) == 0:
                start = start or any(
                    name != _MESH_FOLDER for name in os.listdir(folder))
    return {'results': sorted((name for name in times if float(name) > 0),
                              key=float),
            'start': start, 'decomposed': decomposed}


def _region_solvers(control_dict: Path) -> set[str]:
    try:
        text = control_dict.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return set()
    found = re.search(r'^\s*regionSolvers\s*\{([^}]*)\}', text, re.M)
    return set(re.findall(r'(\S+)\s+\S+\s*;', found.group(1))) \
        if found else set()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def written_dictionaries(case_root) -> dict[str, str]:
    """DP-8889. The dictionaries of its steps an export wrote into
    *case_root*, with their checksums; the hand-off file keeps this."""
    root = Path(case_root)
    return {name: _sha256(path)
            for path in sorted((root / 'system').glob('**/*'))
            if path.is_file() and _OWN_DICTIONARIES.fullmatch(
                name := path.relative_to(root).as_posix())}


def _recorded_dictionaries(case_root: Path) -> dict:
    try:
        found = json.loads((case_root / 'constant' / 'foammesh_handoff.json')
                           .read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    found = found.get('dictionaries') if isinstance(found, dict) else None
    return found if isinstance(found, dict) else {}


def _give_back_dictionary(item: Path, place: Path, name: str, written: dict,
                          moved: list) -> None:
    """DP-8889. A dictionary FoamMesh wrote goes with the mesh it was for.
    The person's stays, under its own name or, where the new export has one
    of that name, beside it."""
    if written.get(name) == _sha256(item):
        return
    if not place.exists():
        replace_retrying(item, place)
        return
    if place.read_bytes() == item.read_bytes():
        return
    number, aside = 1, place.with_name(place.name + '.bak')
    while aside.exists() or item.with_name(aside.name).exists():
        number += 1
        aside = place.with_name(f'{place.name}.bak{number}')
    replace_retrying(item, aside)
    moved.append((name, aside.name))


def _give_back(old: Path, new: Path, inside: str, written: dict,
               moved: list) -> None:
    """Move what is the person's from the *old* case into the *new* one.

    *written* is what the old export wrote (:func:`written_dictionaries`);
    a dictionary that got a new name is added to *moved*.
    """
    for item in sorted(old.iterdir()):
        place, name = new / item.name, f'{inside}{item.name}'
        if item.name == _MESH_FOLDER:
            continue
        if item.is_dir() and not item.is_symlink():
            if not place.exists() and not _may_hold_a_mesh(item, inside):
                replace_retrying(item, place)
                continue
            empty = not any(item.iterdir())
            made = not place.exists()
            place.mkdir(exist_ok=True)
            _give_back(item, place, f'{name}/', written, moved)
            if made and not empty and not any(place.iterdir()):
                place.rmdir()              # it held a mesh and nothing else
        elif _OWN_FILES.fullmatch(name):
            continue
        elif _OWN_DICTIONARIES.fullmatch(name):
            _give_back_dictionary(item, place, name, written, moved)
        else:
            replace_retrying(item, place)


def _may_hold_a_mesh(folder: Path, inside: str) -> bool:
    """Whether *folder* of a case may have a ``polyMesh`` or a dictionary of
    FoamMesh's below it.

    A run can leave thousands of time folders, so those are looked into only
    as far as OpenFOAM puts a mesh: the folder itself, or one for a region.
    """
    if folder.name in ('constant', 'system') or inside == 'system/' or (
            not inside and _PROCESSOR.match(folder.name)):
        return True
    if (folder / _MESH_FOLDER).exists():
        return True
    return bool(_TIME.match(folder.name)) and any(
        (region / _MESH_FOLDER).exists()
        for region in folder.iterdir() if region.is_dir())


def _what_was_kept(kept: dict, regions_missing) -> list[str]:
    """The sentences the export says of the files it left as they were."""
    said = []
    if kept['results']:
        times = kept['results']
        shown = ', '.join(times[:3]) + (
            f' to {times[-1]}' if len(times) > 3 else '')
        said.append(
            f'The results of time {shown} were computed on the mesh that was '
            'in this folder before. They are kept, and may not fit the new '
            'mesh.')
    if kept['start']:
        said.append(
            'The fields in the 0 folder are kept. Check that they name the '
            'patches of the new mesh.')
    if kept['decomposed']:
        said.append(
            'The processor folders are kept without their mesh, which was '
            'cut from the mesh before. Decompose the case again before a '
            'parallel run.')
    if regions_missing:
        said.append(
            'system/controlDict is kept, and its regionSolvers does not name '
            + names_text(regions_missing) + '. Add '
            + ('it' if len(regions_missing) == 1 else 'them')
            + ' before you run OpenFOAM on all regions.')
    return said


@contextmanager
def replacing(target, kind: str, *, overwrite: bool, protected=(),
              said: list | None = None):
    """Run the export body with *target* free, replacing it if asked.

    Without *overwrite*, or with nothing at the target (an empty folder is
    nothing, DP-8755), this does nothing and the export's own "already exists" refusal stands. What to tell the person of
    the files kept in a case folder is added to *said*.
    """
    target = Path(target)
    if not overwrite or is_free(target, kind):
        yield target
        return
    _require_replaceable(target, kind, protected)
    aside = long_paths.beside(
        target, 'replaced', deepest=long_paths.deepest_in(target))
    try:
        replace_retrying(target, aside)
    except PermissionError as error:
        raise in_use(target) from error
    try:
        yield target
    except BaseException:
        put_back_retrying(aside, target)
        raise
    if aside.is_dir():
        kept = kept_data(aside)
        control = Path('system', 'controlDict')
        regions = _region_solvers(target / control)
        moved: list = []
        try:
            _give_back(aside, target, '', _recorded_dictionaries(aside),
                       moved)
        except OSError as error:
            # Nothing of theirs is deleted: what was not moved is still there.
            raise OSError(
                f'The new mesh is in {target}, but not every file that was '
                f'there could be put back ({error}). The rest is in '
                f'{long_paths.spelt(aside)}; '
                'copy it from there.') from error
        if said is not None:
            said.extend(_what_was_kept(kept, sorted(
                regions - _region_solvers(target / control))))
            said.extend(
                f'{name} was not the one FoamMesh wrote. The new export has '
                f'its own, and yours is kept as {kept_as} beside it.'
                for name, kept_as in moved)
    if not delete_whole(aside) and said is not None:           # DP-8890
        said.append(
            f'The mesh that was in {target} before could not be deleted: a '
            'file in it is open in another program or may not be changed. '
            f'What is left of it is in {long_paths.spelt(aside)}.')
