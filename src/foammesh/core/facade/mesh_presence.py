#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Does this case hold a mesh, asked in the words the engine answers in.

DP-62 taught the export gate that a Gmsh run targeting SU2 leaves a mesh
behind without leaving a ``constant/polyMesh`` behind, and answered it
inside :meth:`DomainOperations._classify` as one extra payload key. Every
other reader of "is there a mesh" kept asking for the polyMesh alone, so
the quality surfaces went on reading a meshed SU2 case as an empty one.

This module is that one question, written once, so the window and the
facade payload cannot drift apart. It is deliberately small and free of
session state: it takes a path and an engine id and reads the disk.
"""
from __future__ import annotations

from foammesh.db.configurations_schema import MeshEngine


def native_mesh_artifact(case_path):
    """The mesh file an accepted run wrote, where no polyMesh exists.

    SU2 first, then the ``.msh``, because the SU2 artifact is the one the
    run was asked for; the ``.msh`` is there for every accepted run and is
    what the conversion formats are written from. Either is a mesh the
    user can be handed a file of.

    A run whose quality verdict was refused wrote no accepted artifact and
    is passed over here, because ``accepted_artifact`` reads the run
    manifest rather than the directory.

    Wrapped, because a classification that cannot answer must not stop a
    case from opening -- the caller reads a value, not an exception.
    """
    try:
        from foammesh.core.import_export import ImportExportService
    except Exception:                                         # noqa: BLE001
        return None
    for finder in (ImportExportService.native_su2_artifact,
                   ImportExportService.native_msh_artifact):
        try:
            row = finder(case_path)
        except Exception:                                     # noqa: BLE001
            continue
        path = str((row or {}).get('path') or '')
        if path:
            return path
    return None


def holds_only_the_native_mesh(case_path) -> bool:
    """Whether the case's mesh is the file Gmsh wrote and nothing else.

    DP-7997. Such a mesh has no ``constant/polyMesh`` for checkMesh to read,
    and is written in every format that holds it.
    """
    try:
        from foammesh.core.case import classify_case
        if classify_case(case_path).has_mesh:
            return False
    except Exception:                                         # noqa: BLE001
        return False
    return (bool(native_mesh_artifact(case_path))
            and not _given_up_by_an_unlock(case_path))


def holds_a_mesh(case_path) -> bool:
    """DP-8238. Whether the case has any mesh, of either mesher. A case that
    cannot be read answers yes: a warning too many costs nothing."""
    try:
        from foammesh.core.case import classify_case
        return bool(classify_case(case_path).has_mesh
                    or holds_only_the_native_mesh(case_path))
    except Exception:                                         # noqa: BLE001
        return True


def native_msh_only(case_path):
    """DP-8029. The ``.msh`` that is the whole mesh of the case, or None."""
    from pathlib import Path

    from foammesh.core.import_export import ImportExportService
    if not holds_only_the_native_mesh(case_path):
        return None
    row = ImportExportService.native_msh_artifact(case_path) or {}
    return Path(row['path']) if row.get('path') else None


def _given_up_by_an_unlock(case_path) -> bool:
    """DP-7604. Whether an unlock has discarded the last Gmsh mesh since.

    An unlock takes the case's mesh and leaves the run's own files, so a case
    with no mesh read "Not checked. Run Mesh check" after the next save. The
    publications say which came last. Export's own unlock discards nothing.
    """
    try:
        from foammesh.core.engine.registry import ENGINE_REGISTRY
        from foammesh.core.workflow.task_state_store import (
            EngineTaskStateStore)
        records = EngineTaskStateStore(
            case_path, ENGINE_REGISTRY.get(MeshEngine.GMSH.value)
            ).publications()['publications']
        published = discarded = 0
        for task_id, record in records.items():
            if task_id == 'common.export' or not isinstance(record, dict):
                continue
            if record.get('active'):
                published = max(published, int(record.get('revision') or 0))
            else:
                discarded = max(
                    discarded, int(record.get('deactivated_revision') or 0))
        return discarded > published
    except Exception:                                         # noqa: BLE001
        return False


def has_engine_mesh(case_path, engine: str = '') -> bool:
    """Whether this case holds a mesh the configured engine can have made.

    A polyMesh counts for everyone: it is what the OpenFOAM route
    publishes and what snappyHexMesh writes in place.

    A native artifact counts only for an engine that writes one. Gmsh
    does, and on the SU2 route it is the whole mesh. snappyHexMesh does
    not -- there is no run on which it leaves a ``.msh`` and no polyMesh
    -- so accepting one for snappy would be answering a question about
    one engine with evidence from another. An engine that has not been
    chosen yet is asked both ways, because the case may have been meshed
    before the setting was read.
    """
    try:
        from foammesh.core.case import classify_case
        if classify_case(case_path).has_mesh:
            return True
    except Exception:                                         # noqa: BLE001
        pass
    if str(engine or '').strip().lower() == MeshEngine.SNAPPY.value:
        return False
    return (bool(native_mesh_artifact(case_path))
            and not _given_up_by_an_unlock(case_path))


#: Where a case keeps a polyMesh: itself, a region, a time, a processor.
_POLY_MESHES = tuple(f'{root}{place}/polyMesh' for root in ('', 'processor*/')
                     for place in ('constant', 'constant/*', '[0-9]*'))


def mesh_is_gone(case_path) -> bool:
    """DP-8033. Whether the case certainly holds no mesh of any kind.

    For the words about a step a run was made from: an unlock of a later step
    deletes the mesh and leaves the step locked. In doubt the answer is no.
    """
    try:
        from pathlib import Path

        from foammesh.core.gmsh.manifest import run_documents
        from foammesh.core.jobs.unlock_transaction import kept_run_mesh
        from foammesh.support.openfoam.polymesh import isPolyMesh
        root = Path(case_path)
        if not root.is_dir() or any(isPolyMesh(folder) for place in _POLY_MESHES
                                    for folder in root.glob(place)):
            return False
        if any(not document.get('discarded') and any(folder.glob('mesh.*'))
               for folder, document in run_documents(root)):
            return False
        return not kept_run_mesh(root)
    except Exception:                                         # noqa: BLE001
        return False
