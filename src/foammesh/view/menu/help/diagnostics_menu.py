"""Plan 54 W1: Help → Diagnostics.

The Mesh setup page's Diagnostics fold moves here (R0 inventory A-rows for
`meshingMethodDiagnosticsHeader`): OpenFOAM runtime diagnostics…, Effective
meshing setup… and Re-probe runtimes. They are facts about the machine and
the case's dictionaries, not settings, so they sit with the other reports
under Help. Each action keeps the facade operation it always called
(``mesh.engine.probe``, ``workflow.effective_dictionaries``,
``mesh.plan.derive``); the local API reaches them by ``window.navigate``
(kind ``action``, by object name).
"""
from __future__ import annotations

from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMenu

from foammesh.view.engine_context import WHEN_NOT_SNAPPY, engine_holds
from foammesh.view.facade_client import query, submit

MENU = 'menuDiagnostics'
RUNTIME_ACTION = 'actionRuntimeDiagnostics'
EFFECTIVE_ACTION = 'actionEffectiveMeshingSetup'
REPROBE_ACTION = 'actionReprobeRuntimes'


def _client():
    from foammesh.app import app
    return getattr(app, 'facadeClient', None)


def _engine(client) -> str:
    try:
        values = client.field_values(('mesh.engine',))
        return str(values.get('mesh.engine') or '')
    except Exception:                                        # noqa: BLE001
        return ''


def install(window, menu) -> QMenu:
    """Add the Diagnostics submenu to ``menu`` (Help); returns it."""
    sub = QMenu(window.tr('Diagnostics'), menu)
    sub.setObjectName(MENU)
    sub.setToolTipsVisible(True)
    runtime = QAction(window.tr('OpenFOAM runtime diagnostics…'), window)
    runtime.setObjectName(RUNTIME_ACTION)
    runtime.setToolTip(window.tr(
        'The OpenFOAM runtime this machine meshes with, and the WSL health'))
    runtime.triggered.connect(lambda _checked=False: show_runtime(window))
    effective = QAction(window.tr('Effective meshing setup…'), window)
    effective.setObjectName(EFFECTIVE_ACTION)
    effective.setToolTip(window.tr(
        'The dictionaries (snappyHexMesh) or the mesher plan (Gmsh) this '
        'case meshes with'))
    effective.triggered.connect(lambda _checked=False: show_effective(window))
    reprobe = QAction(window.tr('Re-probe runtimes'), window)
    reprobe.setObjectName(REPROBE_ACTION)
    reprobe.setToolTip(window.tr(
        'Ask the meshers again whether they can run on this machine'))
    reprobe.triggered.connect(lambda _checked=False: reprobe_runtimes(window))
    for action in (runtime, effective, reprobe):
        sub.addAction(action)
    menu.addMenu(sub)

    def enable():
        from foammesh.app import app
        has_case = _client() is not None and _hasCase(_client())
        # DP-9339. The empty window has no project to show the setup of.
        effective.setEnabled(has_case and app.project is not None)
    sub.aboutToShow.connect(enable)
    return sub


def _hasCase(client) -> bool:
    try:
        client.case_id
    except Exception:                                        # noqa: BLE001
        return False
    return True


def show_runtime(window):
    """As the Mesh setup page's "OpenFOAM runtime diagnostics…" did."""
    from foammesh.app import app
    from foammesh.view.main_window.wsl_health_bar import (
        show_runtime_diagnostics)
    return show_runtime_diagnostics(
        window, _client(), getattr(app, 'wslHealth', None))


def show_effective(window):
    """Effective meshing setup…: the dictionaries for snappyHexMesh, the
    engine plan for any other mesher. Returns the submitted task."""
    from widgets import async_message_box as messages
    client = _client()
    if client is None or not _hasCase(client):
        return None
    if engine_holds(_engine(client), *WHEN_NOT_SNAPPY):
        def plan(result):
            if getattr(result, 'status', '') != 'accepted':
                messages.warning(
                    window, window.tr('Effective mesher plan unavailable'),
                    str(getattr(result, 'message', '')
                        or window.tr('The mesher plan is not available.')))
                return
            window.showEffectiveEnginePlan(result.payload or {})
        return submit(client, 'mesh.plan.derive', {}, then=plan)

    def dictionaries(result):
        if getattr(result, 'status', '') != 'accepted':
            messages.warning(
                window, window.tr('Effective meshing setup'),
                str(getattr(result, 'message', '')
                    or window.tr('Generate dictionaries first.')))
            return
        window.showEffectiveSetup(result.payload or {})
    return submit(client, 'workflow.effective_dictionaries', {},
                  then=dictionaries)


def reprobe_runtimes(window) -> list:
    """Re-probe runtimes: every mesher is probed again (``refresh``); the
    answer goes to the status bar. Returns the submitted tasks."""
    client = _client()
    if client is None:
        return []
    try:
        listing = query(client, 'mesh.engine.list').payload or {}
    except Exception:                                        # noqa: BLE001
        listing = {}
    engines = [str(item.get('engine_id') or '')
               for item in listing.get('engines') or ()]
    tasks = []
    status = getattr(window, 'statusBar', None)

    def said(probe, engine_id):
        from foammesh.core.case import route as case_route
        probes = (getattr(probe, 'payload', None) or {}).get('probes') or []
        ready = any(item.get('available') for item in probes)
        reason = next((item.get('reason') for item in probes
                       if item.get('reason')), '')
        text = window.tr('{0}: {1}').format(
            case_route.display_name(engine_id),
            window.tr('ready') if ready else str(
                reason or getattr(probe, 'message', '')
                or window.tr('not available')))
        if callable(status):
            status().showMessage(text, 8000)

    for engine_id in engines:
        if not engine_id:
            continue
        tasks.append(submit(
            client, 'mesh.engine.probe',
            {'engine_id': engine_id, 'timeout_seconds': 3, 'refresh': True},
            then=lambda probe, engine=engine_id: said(probe, engine)))
    if callable(status):
        status().showMessage(window.tr('Probing the meshing runtimes…'), 4000)
    return tasks
