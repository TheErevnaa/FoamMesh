"""Plan 54 W1: the local API's remote control for Mesh settings.

``window.mesh_settings`` and ``window.mesh_resources``
(``core/facade/plan48/w1_routes.py``) press the header, the sheet and the
cores control as a person does; each function takes the window and returns
what the controls then show. Nothing here writes a file: the sheet's fields
go through the facade as their own controls do, and mode and cores are this
machine's (the app settings store writes them).
"""
from __future__ import annotations


def _header(window):
    header = getattr(window, 'meshSettingsHeader', lambda: None)()
    if header is None:
        raise LookupError('the step bar has no Mesh settings header')
    return header


def mesh_settings(window, *, open=None, show_on_open=None,
                  advanced_open=None, change_mesher=None) -> dict:
    """The sheet as shown; ``open`` opens it as the header's route text
    does (or closes it), ``show_on_open`` ticks "Show Mesh settings when a
    project opens", ``advanced_open`` opens or closes the Advanced fold
    (shown for snappyHexMesh in Parallel only), ``change_mesher``
    (``{engine_id, target_solver}``) answers Change mesher…."""
    header = _header(window)
    if open is True:
        if window.showMeshSettings() is None:
            raise LookupError('no case is open: Mesh settings has no case')
    elif open is False:
        window.closeMeshSettings()
    sheet = window.meshSettingsSheet(create=bool(
        show_on_open is not None or advanced_open is not None
        or change_mesher is not None))
    if show_on_open is not None:
        if sheet is None:
            raise LookupError('no case is open: Mesh settings has no case')
        sheet.showOnOpenBox().setChecked(bool(show_on_open))
    if advanced_open is not None:
        if not sheet.advancedOffered():
            raise ValueError('Advanced is offered for snappyHexMesh in '
                             'Parallel mode only')
        sheet.advancedHeader().setChecked(bool(advanced_open))
        sheet._syncAdvanced()
    changed = None
    if change_mesher is not None:
        if not isinstance(change_mesher, dict) or not (
                change_mesher.get('engine_id')
                or change_mesher.get('target_solver')):
            raise ValueError('change_mesher is {engine_id, target_solver}')
        from foammesh.core.case import route as routes
        engine = str(change_mesher.get('engine_id') or '')
        target = str(change_mesher.get('target_solver') or '')
        if engine and engine not in routes.MESHERS:
            raise ValueError(f'{engine} is not a mesher')
        if target and target not in routes.TARGETS:
            raise ValueError(f'{target} is not a target')
        changed = sheet.pressChangeMesher(change_mesher)
    answer = {'header': header.readout()}
    if sheet is not None:
        answer['sheet'] = sheet.readout()
    else:
        answer['sheet'] = {'shown': False}
    if changed is not None:
        answer['change_requested'] = bool(changed)
    return answer


def mesh_resources(window, *, mode=None, cores=None) -> dict:
    """The header's "N cores" control: mode (auto, serial, parallel) and
    cores, kept for this machine and applied to the next run. Cores above
    the machine's are lowered; ``note`` says so."""
    header = _header(window)
    note = ''
    if mode is not None or cores is not None:
        held = header.resources()
        wanted_mode = mode if mode is not None else (
            'parallel' if cores else held.mode)
        result = header.setResources(
            str(wanted_mode), int(cores if cores is not None
                                  else held.cores or 0))
        note = result.get('note', '')
    return {**header.readout(), 'note': note}
