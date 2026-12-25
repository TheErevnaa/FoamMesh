#!/usr/bin/env python
# -*- coding: utf-8 -*-

from PySide6.QtCore import QObject
from pathlib import Path
import shutil

from foammesh.db.project import Project
from foammesh.db.configurations import FILE_NAME as CONFIGURATIONS_FILE
from foammesh.settings.local_settings import UNREADABLE_FILE_NAME
from foammesh.core.case import sidecar
from foammesh.core.case import (
    CaseKind,
    CaseMetadata,
    MeshOrigin,
    classify_case,
    fingerprint_poly_mesh,
    load_case_metadata,
    save_case_metadata,
)


class ProjectManager(QObject):
    def __init__(self, event_bus=None):
        super().__init__()
        self._eventBus = event_bus

    def createProject(self, path):
        path.mkdir()

        project = Project(path, event_bus=self._eventBus)
        project.new()

        return project

    def openProject(self, path):
        project = Project(path, event_bus=self._eventBus)
        project.open()

        return project

    def classifyCase(self, path):
        """Inspect a candidate case without creating files or acquiring locks."""
        return classify_case(path)

    def createInPlaceCase(self, path, route=None):
        """Create a FoamMesh sidecar in a new or empty native case directory.

        The caller is responsible for adding the minimum OpenFOAM skeleton.  It
        is intentionally separate from the authored ``createProject`` path.

        Plan 54 R1. *route* (``core.case.route.Route``) is the mesher and the
        target the case is made with: both are in the configuration before
        this returns, and a failure to write them leaves no case behind.
        """
        path = Path(path)
        if path.exists():
            classification = classify_case(path)
            if classification.kind is not CaseKind.EMPTY:
                raise FileExistsError(f'new case directory is not empty: {path}')
        else:
            path.mkdir(parents=True)
        if route is None:
            return self._initializeInPlace(path, CaseKind.EMPTY)
        return self._initializeInPlace(path, CaseKind.EMPTY, route=route)

    def openInPlaceCase(self, path):
        """Open/adopt a case whose native OpenFOAM root is *path*.

        Raw meshes are adopted without copying or changing ``constant/polyMesh``.
        A sidecar is created only after classification succeeds.  Existing
        FoamMesh sidecars are opened in place.
        """
        path = Path(path)
        classification = classify_case(path)
        if classification.kind is CaseKind.FOAMMESH_CASE:
            sidecar.complete(path)      # DP-7757
            if not (path / 'foammesh' / CONFIGURATIONS_FILE).is_file():
                raise ValueError('cannot open case in place: FoamMesh sidecar configuration is missing')
            project = Project(path, storage_path=path / 'foammesh', event_bus=self._eventBus)
            try:
                project.open()
                load_case_metadata(path)
                project.acceptExternalChanges()
            except Exception:
                project.close()
                raise
            return project
        if classification.kind not in {
                CaseKind.EMPTY, CaseKind.OPENFOAM_CASE, CaseKind.RAW_POLY_MESH_CASE}:
            details = '; '.join(classification.reasons) or classification.kind.value
            raise ValueError(f'cannot open case in place: {details}')
        return self._initializeInPlace(path, classification.kind, classification.poly_mesh_path)

    #: DP-6974. What a FoamMesh sidecar holds before its configuration and
    #: ``project.json`` are written: the lock, its note and the local
    #: settings (and the damaged ones set aside, DP-6976), plus temporaries.
    #: A ``foammesh`` folder holding only these is the leftover of a create
    #: that never finished, and is made again.
    RECREATABLE_SIDECAR_FILES = frozenset({
        'local.cfg', UNREADABLE_FILE_NAME, 'case.lock', 'case.lock.info.json'})

    @classmethod
    def _leftoverSidecar(cls, sidecar):
        """DP-6974. ``(reusable, others)`` for an existing ``foammesh`` folder
        with no ``project.json``: reusable when it holds nothing FoamMesh
        would not write again itself; ``others`` names what else it holds."""
        others = sorted(
            entry.name for entry in sidecar.iterdir()
            if not (entry.is_file() and (
                entry.name in cls.RECREATABLE_SIDECAR_FILES
                or entry.name.endswith('.tmp'))))
        return not others, others

    def _initializeInPlace(self, path, kind, poly_mesh_path=None, route=None):
        sidecar = path / 'foammesh'
        # DP-6974. A `foammesh` folder with no `project.json` raised a raw
        # FileExistsError here. Empty, or holding only what an unfinished
        # create leaves, it is made again in place; holding anything else it
        # is refused in a sentence, and nothing in it is touched.
        existing = None
        if sidecar.is_dir():
            reusable, others = self._leftoverSidecar(sidecar)
            if not reusable:
                shown = ', '.join(others[:5]) + (', ...' if len(others) > 5 else '')
                raise ValueError(
                    f'cannot open case in place: its "foammesh" folder has no '
                    f'project.json, so it is not a FoamMesh case, and it holds '
                    f'other files ({shown}) that FoamMesh will not overwrite. '
                    f'Move or rename the "foammesh" folder in {path} (or put '
                    f'its project.json back) and open the case again')
            existing = {entry.name for entry in sidecar.iterdir()}
        elif sidecar.exists():
            raise ValueError(
                f'cannot open case in place: {sidecar} is a file where '
                f'FoamMesh keeps its "foammesh" folder. Move or rename it and '
                f'open the case again')
        else:
            sidecar.mkdir(exist_ok=False)
        project = None
        try:
            project = Project(path, storage_path=sidecar, event_bus=self._eventBus)
            project.new()
            if route is not None:
                from foammesh.core.case import route as case_route
                case_route.write_new(project.db(), route)
            if kind is CaseKind.RAW_POLY_MESH_CASE:
                save_case_metadata(
                    path,
                    CaseMetadata.external_mesh(
                        fingerprint_poly_mesh(poly_mesh_path),
                        origin=MeshOrigin.OPENED_NATIVE,
                        provenance={'adopted_from': str(path.resolve())}))
            else:
                save_case_metadata(path, CaseMetadata())
            project.acceptExternalChanges()
            return project
        except Exception:
            # This sidecar was created by this call and contains only
            # FoamMesh-owned files.  Remove it on failure while leaving the
            # native case, including constant/polyMesh, untouched.
            if project is not None:
                project.close()
            if existing is None:
                shutil.rmtree(sidecar, ignore_errors=True)
            else:
                # DP-6974. A leftover sidecar this call reused: only what
                # this call wrote goes again. DP-6976. A damaged local.cfg it
                # set aside was there before, under its own name.
                for entry in sidecar.iterdir():
                    if entry.name not in existing | {UNREADABLE_FILE_NAME}:
                        if entry.is_dir():
                            shutil.rmtree(entry, ignore_errors=True)
                        else:
                            entry.unlink(missing_ok=True)
            raise
