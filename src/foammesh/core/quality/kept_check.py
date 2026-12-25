"""The check of a mesh, kept with that mesh and brought back with it (DP-7975).

MEASURED: every step of a checked snappy run was undone, until the case had no
mesh, and done again. Quality read done and Export was open, and the verdict
said "Not checked": Undo deletes the results with the last mesh, and nothing
kept them with the stage Redo comes back to.

A check counts for one mesh. What is kept and what is put back here is only
what names, by its content, exactly the mesh in the case; the verdict shown is
still decided where it always is (:meth:`MeshCheckService.load_report`).
"""
from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path

from foammesh.support.utils import replace_retrying

logger = logging.getLogger(__name__)

QUALITY = Path('foammesh') / 'quality'
SETS = Path('constant') / 'polyMesh' / 'sets'
_ARTIFACTS = 'check-artifacts'
#: Kept with the mesh on its own (DP-7832).
_OWN_WAY = ('layer-coverage.json',)


def mesh_digest(case_path) -> str:
    """What the reports of a check call the mesh in the case; '' without."""
    from foammesh.core.case.model import fingerprint_poly_mesh
    try:
        return str(fingerprint_poly_mesh(
            Path(case_path) / 'constant' / 'polyMesh').digest)
    except (OSError, ValueError):
        return ''


def checked(case_path) -> bool:
    """Whether the case has the report of a check of the mesh in it."""
    from .checkmesh_service import (
        NATIVE_CHECK, SU2_READINESS_CHECK, MeshCheckService)
    for check in (NATIVE_CHECK, SU2_READINESS_CHECK):
        try:
            report = MeshCheckService.load_report(case_path, check)
        except (OSError, TypeError, ValueError):
            continue
        if report is not None and not report.stale:
            return True
    return False


def keep(case_path, folder) -> bool:
    """Keep in *folder* what was found about the mesh in the case. An earlier
    copy stays when nothing on disk is about this mesh."""
    case, folder = Path(case_path), Path(folder)
    quality = case / QUALITY
    if not quality.is_dir():
        return False
    digest = mesh_digest(case)
    found = _about(quality, digest)
    if not found:
        return False
    staging = folder.with_name(f'.{folder.name}.tmp')
    shutil.rmtree(staging, ignore_errors=True)
    try:
        for name in found:
            _copy(quality / name, staging / 'quality' / name)
        from .failed_cells import sets_of_this_mesh
        if checked(case) and sets_of_this_mesh(case):
            _copy(case / SETS, staging / 'sets')
        if folder.exists():
            shutil.rmtree(folder)
        replace_retrying(staging, folder)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return True


def put_back(case_path, folder) -> bool:
    """Make what *folder* keeps about the mesh now in the case the case's
    again. What it holds of another mesh is left where it is."""
    case, folder = Path(case_path), Path(folder)
    kept = folder / 'quality'
    if not kept.is_dir():
        return False
    digest = mesh_digest(case)
    found = _about(kept, digest)
    for name in found:
        _copy(kept / name, case / QUALITY / name)
    if found and (folder / 'sets').is_dir() and checked(case):
        shutil.rmtree(case / SETS, ignore_errors=True)
        _copy(folder / 'sets', case / SETS)
    return bool(found)


def _about(quality: Path, digest: str) -> list[Path]:
    """The files and folders in *quality*, relative to it, about the mesh
    *digest* names."""
    if not digest:
        return []
    found = [path.relative_to(quality) for path in (
        *sorted(quality.glob('*.json')),
        *sorted(quality.glob('waivers/*.json')))
        if path.name not in _OWN_WAY and _mesh_named(path) == digest]
    for current in sorted(quality.glob(f'{_ARTIFACTS}/*/current.json')):
        if _mesh_named(current) != digest:
            continue
        revision = current.with_name(str(_read(current).get('revision') or ''))
        if revision != current.parent and (
                revision / 'manifest.json').is_file():
            found += [current.relative_to(quality),
                      revision.relative_to(quality)]
    return found


def _read(path: Path) -> dict:
    try:
        document = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


def _mesh_named(path: Path) -> str:
    """The mesh a record says it is about; '' when it does not say."""
    document = _read(path)
    evidence = document.get('evidence')
    for held, name in ((document, 'mesh_fingerprint'),
                       (document, 'subject_mesh_fingerprint'),
                       (evidence, 'subject_mesh_fingerprint'),
                       (document, 'mesh_identity')):
        if isinstance(held, dict) and held.get(name):
            return str(held[name])
    return ''


def _copy(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        # Without the times of the originals: a set older than the mesh is
        # taken for one of the mesh before it (DP-2722).
        shutil.copytree(source, target, dirs_exist_ok=True,
                        copy_function=shutil.copyfile)
        return
    staging = target.with_name(f'{target.name}.tmp')
    shutil.copyfile(source, staging)
    replace_retrying(staging, target)
