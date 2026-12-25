#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Authored export page as a thin desktop-facade client."""
import asyncio

import qasync
from PySide6.QtCore import Signal

from foammesh.app import app
from foammesh.core import display_unit
from foammesh.core.facade.errors import FacadeError
from foammesh.core.jobs import pipeline_cancel
from foammesh.view.step_page import StepPage
from widgets.progress_dialog import ProgressDialog

from .export_form import (
    EXPORT_OPERATIONS, MESH_FORMATS, extrude_payload, inline_export_page)
from .export_2D_plane_dialog import Export2DPlaneDialog
from .export_2D_wedge_dialog import Export2DWedgeDialog
from foammesh.view.facade_client import query


def _start_run():
    return pipeline_cancel.start(
        getattr(getattr(app, 'project', None), 'path', None) or '')


def _cancel_with(page, run, progress, said: str) -> None:
    """Give *progress* its Cancel: it stops *run* and what the case runs.

    DP-7935. Once the export is being put in its place it is too late, and
    the window says so instead of a Cancel that goes on for ever.
    """
    async def stop():
        answer = await app.facadeClient.cancel_active_jobs()
        payload = getattr(answer, 'payload', None) or {}
        if payload.get('pipeline_committing') and progress.isRunning():
            progress.setLabelText(page.tr(
                'Too late to cancel: the export is being finished.'))

    def cancel():
        progress.setLabelText(said)
        pipeline_cancel.cancel_all(run.case_path)     # before the next step
        page._cancelTask = asyncio.ensure_future(stop())

    progress.cancelClicked.connect(cancel)
    progress.stopsJobs = True                                        # DP-8458


def _was_cancelled(run, error=None) -> bool:
    details = getattr(error, 'details', None) or {}
    return run.cancelled or details.get('outcome') == 'cancelled'


class ExportPage(StepPage):
    OUTPUT_TIME = 4

    #: R104/R162. A file was written. Measured on both engines: the dialog
    #: reported "Export completed" over a full `case/` tree and the Export
    #: row of the outline stayed grey, because nothing told the workflow
    #: that the thing it was waiting for had happened.
    exported = Signal()

    def __init__(self, ui):
        super().__init__(ui, ui.exportPage)
        self._dialog = None
        self._ui.export_.setText(self.tr('Export mesh'))
        self._connectSignalsSlots()

    def isNextStepAvailable(self):
        return False

    def canExport(self) -> bool:
        """Whether this case holds a mesh worth writing out (R50).

        The Export buttons were live on a case with no geometry, no region
        and no mesh, where pressing one can only produce a failure or an
        empty case directory. A probe that cannot answer never takes the
        buttons away: a disabled Export the user cannot explain is worse
        than an Export that fails with a message.

        DP-62. It used to ask only whether there is a ``constant/polyMesh``,
        and a Gmsh run targeting SU2 publishes none: the solver reads the
        file Gmsh wrote. MEASURED in leg t7-su2 -- ten cases meshed, ten
        exports refused, every one of them on this line, with a ``mesh.su2``
        sitting in the run directory the whole time. So the question is the
        wider one, and the older key is still the fallback for a payload
        written before there was a wider one to ask.
        """
        try:
            payload = query(app.facadeClient, 'case.classify').payload or {}
        except Exception:                                     # noqa: BLE001
            return True
        return bool(payload.get('has_exportable_mesh',
                                payload.get('has_mesh', True)))

    def _updateControlButtons(self):
        # R50. Called from `updateWorkingStatus()` every time the page is
        # shown, which is when the mesh either exists or does not.
        exportable = self.canExport()
        for button in (self._ui.export_, self._ui.export2DPlane,
                       self._ui.export2DWedge):
            button.setEnabled(exportable)
        message = getattr(self._ui, 'validationMessage', None)
        if message is not None:
            message.setText('' if exportable else self.tr(
                'There is no mesh in this case yet, so there is nothing to '
                'export. Mesh it first.'))

    def _connectSignalsSlots(self):
        self._ui.export_.clicked.connect(self._openExport3DDialog)
        self._ui.export2DPlane.clicked.connect(self._openExport2DPlaneDialog)
        self._ui.export2DWedge.clicked.connect(self._openExport2DWedgeDialog)

    #: Plan 28 WP3. The mesh-file formats this page offers. The in-case
    #: utilities (``openfoam_format``, ``fluent``) rewrite the case in place
    #: rather than producing a deliverable at a destination, so they do not
    #: belong behind a "where do you want it" dialog; they stay on the menu.
    #:
    #: Plan 31 FC-F, ledger row ``export-formats-unexposed``. MED and UNV are
    #: here because FC-A measured that the Gmsh writer keeps every physical
    #: group name in them and this list was the reason no user could ask for
    #: one: MEASURED on the merged tree before this change, the entries the
    #: dialog could list were openfoam, vtk, gmsh, cgns and su2, and nothing
    #: else -- the two ``FormatSpec`` rows FC-A added fed a registry the
    #: dialog does not read. ``.vtk`` from the same writer is deliberately
    #: still absent: FC-A measured it back with the right element counts and
    #: no physical groups at all.
    #:
    #: Plan 33 EXPORT-04. Both lists live in ``export_form`` now, beside the
    #: form that reads them, and are bound here under the names this page has
    #: always offered them under. Two copies of "which operation writes which
    #: format" is exactly the second home this package exists to remove.
    MESH_FORMATS = MESH_FORMATS

    #: entry_id -> the operation that writes it. OpenFOAM keeps the authored
    #: pipeline it has always used; the rest are single-file writers.
    EXPORT_OPERATIONS = EXPORT_OPERATIONS

    @qasync.asyncSlot()
    async def _openExport3DDialog(self):
        await self.openExportDialog()

    async def openExportDialog(self) -> bool:
        """Choose a format and a destination, then write it. Awaitable.

        The wizard's Export row needs to know whether an export actually
        happened before it marks the workflow complete, so this resolves to
        that answer rather than firing a signal into the dark.

        Plan 33 EXPORT-04. When the Export step is on screen, its form has
        already been answered and the press is an export of what the reader
        can see; opening a window to ask the same questions a second time is
        the fault this package exists to remove.
        """
        step = inline_export_page()
        if step is not None:
            # UXA7 (#56). Once the mesh is written and nothing has been
            # changed, the press opens the folder and exports nothing.
            if step.openFolderMode():
                step.openFolder()
                return False
            return bool(await step.runExport())
        # Plan 43 LY13 (D6). There is no second window: the Export page is
        # the one place an export is asked for. A press that arrives while
        # that page is not on screen takes the reader to it, and the export
        # is then the reader's to start with what the page shows.
        refusal = await app.window._stepManager.showExportPage()
        self._ui.statusbar.showMessage(refusal or self.tr(
            'Nothing is exported yet: check this page, then press Export.'),
            12000)
        return False

    def _openExport2DPlaneDialog(self):
        self._openExportDialog(Export2DPlaneDialog(self._widget), True)

    def _openExport2DWedgeDialog(self):
        self._openExportDialog(Export2DWedgeDialog(self._widget), True)

    def _openExportDialog(self, dialog, to2d=False):
        self._dialog = dialog
        self._dialog.accepted.connect(lambda: self._export(to2d))
        self._dialog.rejected.connect(self._ui.menubar.repaint)
        self._dialog.open()

    @staticmethod
    def _options_payload(options):
        # Plan 33 EXPORT-04. One spelling of the extrusion payload, in the
        # module the form lives in, because the inline step writes the same
        # one and a second copy is a second chance to send a solver a wedge
        # with somebody else's angle in it.
        return extrude_payload(options)

    def _chosenOperation(self, to2d: bool) -> str:
        """Which writer the user picked.

        The 2D dialogs extrude into an OpenFOAM case and offer no format, so
        they always take the authored route; so does a 3D dialog opened
        before the format list arrived.
        """
        if to2d or not hasattr(self._dialog, 'selectedFormat'):
            return 'case.export.authored'
        return self.EXPORT_OPERATIONS.get(
            self._dialog.selectedFormat(), 'case.export.authored')

    @qasync.asyncSlot()
    async def _export(self, to2d=False):
        await self._runExport(to2d)

    async def _runExport(self, to2d=False) -> bool:
        """Write what the open dialog asked for."""
        # Plan 54 Addendum A (A1). Export waits for a background pack of
        # the mesh into the project file that is still running.
        project = getattr(app, 'project', None)
        if project is not None:
            from foammesh.core.case import project_files
            await asyncio.to_thread(project_files.wait_for_pack, project.path)
        operation = self._chosenOperation(to2d)
        parameters = {'destination': str(self._dialog.projectPath())}
        # The 2D dialogs are an extrusion by construction; the shared form
        # carries the same choice as a setting, and either way the regions
        # and the extrusion travel with the destination.
        extruding = to2d or bool(
            getattr(self._dialog, 'dimensionality', lambda: '')())
        if extruding:
            boundaries, options = self._dialog.extrudeOptions()
            parameters.update({'boundaries': boundaries,
                               'options': self._options_payload(options)})
        return await self.runExportOperation(operation, parameters)

    async def runExportOperation(self, operation, parameters) -> bool:
        """Run one export operation, and say whether a file was produced.

        Plan 33 EXPORT-04. The step page reaches this rather than repeating
        it: what an export needs around it -- a saved case, a progress
        window, a cleared stage, the console, and the one announcement that
        settles the Export row -- is the same act wherever it was asked for.
        """
        # Exporting from a case that lives in the temporary directory produces
        # a real deliverable whose source is about to be swept, so the case
        # gets a home first.
        if not await app.window._requireSavedCase(self.tr('exporting')):
            return False
        # Plan 39 VI1 (F6b). Cancel asks the case to stop what it is running,
        # the same request every other progress surface makes.
        progress = ProgressDialog(self._widget, self.tr('Mesh exporting'),
                                  cancelable=True, autoCloseOnCancel=False,
                                  onViewport=True)
        progress.setLabelText(self.tr('Preparing…'))
        # DP-7935. The run of the case from here, before the command that
        # exports has begun: a Cancel holds from the first moment, and closing
        # the window asks about it.
        run = _start_run()
        _cancel_with(self, run, progress, self.tr('Cancelling the export…'))
        progress.open()
        self.lock()
        # C31-12. `clearResult()` schedules its write now, and this one clears
        # the stage *before* the export writes it again, so it is awaited: a
        # clear that landed after the export would drop the result the export
        # had just recorded.
        console = app.consoleView
        try:
            cleared = self.clearResult()
            if cleared is not None:
                await cleared
            console.clear()
            run.check()
            if operation in ('case.export.authored',
                             'case.export.foammesh', 'case.open_in_flow'):
                # The authored pipeline runs OpenFOAM utilities and has
                # progress to report, and the FoamMesh file is packed from
                # it. The other single-file writers do not run anything, and
                # a callback they never call is only noise.
                parameters = dict(parameters,
                                  on_line=console.append,
                                  on_progress=progress.setLabelText)
            elif operation.startswith('case.export.') and \
                    operation != 'case.export.format_convert':
                # DP-9001. The project file is written after the export, and
                # the page said "Preparing" for all of it.
                progress.setLabelText(self.tr('Writing the exported file…'))
                parameters = dict(parameters,
                                  on_progress=progress.setLabelText)
            self.lastPayload, self.lastRefusal = {}, None
            if operation in ('case.export.fluent',
                             'case.export.format_convert'):    # DP-8878
                from foammesh.view.main_window.engine_branch import (
                    stage_timeout_parameters)
                parameters = {**parameters, **stage_timeout_parameters()}
            result = await app.facadeClient.run(operation, parameters)
            # DP-7039. What the run answered, for the Open in button.
            self.lastPayload = dict(result.payload or {})
            if result.status != 'accepted':
                payload = result.payload or {}
                raise RuntimeError(next(
                    (str(payload[key]) for key in ('error', 'message', 'reason')
                     if str(payload.get(key) or '').strip()),
                    self.tr('the export operation failed and gave no reason')))
            # DP-7277. What the writer warned of was only in the history.
            warnings = self.lastPayload.get('warnings') or ()
            for warning in warnings:
                console.append(display_unit.in_text(
                    self.tr('Warning: {0}').format(warning)))
            # DP-8090. And so was what it noted of the file it wrote.
            for note in self.lastPayload.get('notes') or ():
                if note not in warnings:
                    console.append(display_unit.in_text(
                        self.tr('Note: {0}').format(note)))
            # DP-7224. Every export also writes the FoamMesh file into the
            # project file; the console says whether it did, and why not.
            alongside = self.lastPayload.get('foammesh_file')
            if isinstance(alongside, dict):
                if alongside.get('written'):
                    console.append(self.tr(
                        'The FoamMesh file was updated: {0}').format(
                            alongside.get('path') or ''))
                else:
                    console.appendError(self.tr(
                        'The FoamMesh file was not written: {0}').format(
                            display_unit.in_text(
                                alongside.get('reason') or '')))
            if operation == 'case.open_in_flow':
                # DP-7394. A host that took the file has not opened it yet.
                said = (self.tr('Saved. Sent to {0}')
                        if self.lastPayload.get('sent')
                        else self.tr('Saved and opened in {0}'))
                progress.finish(said.format(
                    self.lastPayload.get('app_name') or 'FoamFlow'))
            elif isinstance(alongside, dict) and not alongside.get('written'):
                # DP-8431. Why, and what to do, stood in the console alone.
                progress.finish(self.tr(
                    'Export completed; the FoamMesh file was not written. '
                    '{0}').format(display_unit.in_text(
                        alongside.get('reason') or '')).strip())
            else:
                progress.finish(self.tr('Export completed'))
            # R104/R162. The one moment at which the Export task is finished,
            # whichever button opened the dialog. It used to be announced only
            # to the progress dialog the user was about to dismiss.
            # The run is over by then: what is done after it is no part of it.
            pipeline_cancel.finish(run)
            self.exported.emit()
            return True
        except Exception as error:
            # Plan 32 check 8. This branch used to call `clearResult()`, and
            # `artifact.stage.clear` is not a private tidy-up: when it removes
            # anything it returns through `_artifact_result` with
            # `invalidates=('mesh', 'quality')` and publishes
            # ARTIFACT_MESH_CHANGED. So the one branch that runs when an
            # export produced no file was the branch that told the rest of the
            # application the mesh had changed -- staling the quality reports
            # and dropping the viewport actor over an SU2 writer that was
            # unavailable or a destination that was not writable. A failed
            # optional export is a statement about the export. The accepted
            # native result stays inspectable; the pre-write clear above is
            # the only clear this method performs.
            # DP-6684. An error with no text of its own still says what
            # stopped the export, in the console and in the dialog alike.
            reason = str(error).strip() or self.tr(
                'the export stopped with no message ({0})').format(
                    type(error).__name__)
            # DP-7389. The button that asked says the reason on its page too,
            # and a connected program gets the refusal with its code.
            self.lastPayload = {'message': reason}
            if isinstance(error, FacadeError):
                self.lastRefusal = error
            reason = display_unit.in_text(reason)                # DP-8189
            stopped = _was_cancelled(run, error)
            # DP-8113. A Cancel is no error, and not written in red.
            (console.append if stopped else console.appendError)(reason)
            if stopped:
                console.append(self.tr('Export cancelled.'))
                progress.finish(self.tr('Export cancelled'))
            elif operation == 'case.open_in_flow':
                progress.finish(self.tr('Not opened: {0}').format(reason))
            else:
                progress.finish(self.tr('Export failed: {0}').format(reason))
            return False
        finally:
            pipeline_cancel.finish(run)
            if run.quiet:                       # the case is being closed
                progress.close()
            self.unlock()

    async def saveFoamMesh(self, file, parameters) -> dict:
        """DP-7330. The writing half of the Export page's Save:
        the hand-off FoamFlow and SU2Flow read goes into the project file
        *file*, then that file is packed whole, its mesh included.

        *parameters* are those of ``case.export.foammesh``; ``None`` leaves
        the hand-off out (a case with no mesh). Answers ``{handed_over,
        reason}``: a refused hand-off is a reason, and the file is packed
        all the same. A file that cannot be packed raises. The project was
        saved, not exported, so no earlier export is cleared and
        ``exported`` stays silent.
        """
        progress = ProgressDialog(
            self._widget, self.tr('Saving {0}').format(file.path.name),
            cancelable=True, autoCloseOnCancel=False, onViewport=True)
        progress.setLabelText(self.tr('Preparing…'))
        run = _start_run()                                           # DP-7935
        _cancel_with(self, run, progress, self.tr('Cancelling…'))
        progress.open()
        self.lock()
        answer = {'handed_over': False, 'reason': ''}
        try:
            if parameters is not None:
                with file.saving_whole():               # DP-8325
                    answer = await self._writeHandOff(parameters, progress)
                if run.cancelled and not answer['handed_over']:
                    answer['reason'] = self.tr('it was cancelled')
            progress.hideCancelButton()
            progress.setLabelText(self.tr('Saving the FoamMesh file'))
            await asyncio.to_thread(file.save, include_mesh=True)
            return answer
        finally:
            pipeline_cancel.finish(run)
            progress.close()
            self.unlock()

    async def _writeHandOff(self, parameters, progress) -> dict:
        console = app.consoleView
        try:
            result = await app.facadeClient.run('case.export.foammesh', dict(
                parameters, on_line=console.append,
                on_progress=progress.setLabelText))
            if result.status == 'accepted':
                return {'handed_over': True, 'reason': ''}
            payload = result.payload or {}
            reason = str(payload.get('error') or payload.get('message')
                         or payload.get('reason') or '').strip()
        except Exception as error:                           # noqa: BLE001
            reason = str(error).strip() or type(error).__name__
        reason = reason or self.tr('no reason was given')
        console.appendError(display_unit.in_text(reason))
        return {'handed_over': False, 'reason': reason}
