"""What the window does for the Gmsh route's picture, movie and watch controls.

Plan 48 GM11b (DP-4410, DP-4055).  The window and the local API reach the
same code: this class is what the window registers on the case session
(:func:`foammesh.core.facade.plan48.gm13_routes.register_window_actions`), and
the File menu entries (Save as picture, Record movie, Watch pattern) call the
same methods, so a control a person has in the window is a route on the API
and the two cannot differ.

The viewport and the timers live on the GUI thread.  A call from another
thread (the API's) is handed over with :func:`on_gui_thread` and waited for.
"""
from __future__ import annotations

import asyncio
import tempfile
import threading
from pathlib import Path

from PySide6.QtCore import QCoreApplication

from foammesh.core.facade.domain_operations import TaskLockedError
from foammesh.core.facade.plan48.gm11b_routes import ensure_folder
from foammesh.support import being_drawn
from foammesh.support.whole_files import Part, whole


def on_gui_thread(function, *args, timeout: float = 600.0):
    """Run ``function(*args)`` on the GUI thread; its value or its exception."""
    from PySide6.QtCore import QCoreApplication, QThread, QTimer

    application = QCoreApplication.instance()
    if application is None or QThread.currentThread() is application.thread():
        return function(*args)
    done, turn = threading.Event(), threading.Lock()
    box: dict = {}

    def run():
        # DP-8610. What was refused below is not done after all, later.
        if not turn.acquire(blocking=False):
            return
        try:
            box['value'] = function(*args)
        except BaseException as error:                # noqa: BLE001
            box['error'] = error
        finally:
            done.set()

    QTimer.singleShot(0, application, run)
    if not done.wait(timeout):
        raise ValueError(
            'the window did not answer in time, and nothing was done'
            if turn.acquire(blocking=False) else
            'the window did not end this in time; it is still at it')
    if 'error' in box:
        raise box['error']
    return box.get('value')


#: Seconds given to the window between two frames of a movie.
BETWEEN_FRAMES = 0.01


class WatchPattern:
    """File > Watch pattern: merge what matches when it appears or changes."""

    def __init__(self, merge, parent=None, tell=None):
        from PySide6.QtCore import QTimer

        self._merge = merge
        self._tell = tell
        self._timer = QTimer(parent)
        self._timer.timeout.connect(self.scan_once)
        self._pattern = ''
        self._interval = 0.0
        self._seen: dict | None = None
        self.merged: list = []
        self.refused: list = []
        self.last_error = ''

    def start(self, pattern, interval) -> dict:
        from foammesh.core.gmsh import import_formats as formats

        try:
            seconds = formats.check_watch_interval(interval)
            if not str(pattern).strip():
                raise formats.ImportRefusal(
                    f'enter a file pattern such as {formats.WATCH_EXAMPLE}')
        except formats.ImportRefusal as error:
            raise ValueError(str(error)) from error
        self._pattern = str(pattern)
        self._interval = seconds
        self._seen = None
        self.merged, self.refused, self.last_error = [], [], ''
        self._timer.start(int(seconds * 1000))
        self._scan()
        if self.active() and not (self.merged or self.refused or self._seen):
            self._say(QCoreApplication.translate(
                'MainWindow', 'Watch pattern: nothing matches {0} yet.'
            ).format(self._pattern))
        return self.status()

    def stop(self) -> dict:
        self._timer.stop()
        return self.status()

    def active(self) -> bool:
        return self._timer.isActive()

    def status(self) -> dict:
        return {'active': self.active(), 'pattern': self._pattern,
                'interval': self._interval, 'merged': list(self.merged),
                'refused': list(self.refused), 'error': self.last_error}

    def _say(self, text: str) -> None:
        if self._tell is not None:
            self._tell(text)

    def _sayWhatCame(self, done, refused, note, again=()) -> None:
        """DP-8780, DP-8781. What a scan merged and what it did not, with
        the reason: a refused file was in the status of the API alone."""
        def names(paths):
            said = ', '.join(Path(path).name for path in paths[:3])
            more = len(paths) - 3
            return said if more <= 0 else QCoreApplication.translate(
                'MainWindow', '{0} and {1} more').format(said, more)

        said = []
        if refused:
            said.append(QCoreApplication.translate(
                'MainWindow', 'Watch pattern did not merge {0}: {1}.').format(
                    names([path for path, _reason in refused]),
                    str(refused[0][1]).rstrip('.')))
        if done:
            said.append(QCoreApplication.translate(
                'MainWindow', 'Watch pattern merged {0} into the Gmsh model.'
            ).format(names(done)))
            if again:                                        # DP-8898
                said.append(QCoreApplication.translate(
                    'MainWindow', 'The model still holds what {0} brought in '
                    'before, so it is there twice.').format(names(again)))
            if note:
                said.append(note)
        if said:
            self._say(' '.join(said))

    def scan_once(self) -> list:
        """One scan; the files merged this time."""
        try:
            return self._scan()
        except TaskLockedError as error:
            self._say(str(error))
            return []

    def _scan(self) -> list:
        """DP-8430. The watch ends at the lock of a mesh: a file refused by
        it would not be looked at again after the unlock."""
        from foammesh.core.gmsh import import_formats as formats

        try:
            changed, self._seen = formats.watch_scan(self._pattern, self._seen)
        except formats.ImportRefusal as error:
            self.last_error = str(error)
            self._timer.stop()
            self._say(self.last_error)
            return []
        done, refused, note, again = [], [], '', []
        for path, reason in changed:
            if reason:
                refused.append((path, reason))
                continue
            try:
                answer = self._merge(path)
            except TaskLockedError as error:
                self.last_error = str(error)
                self._timer.stop()
                self._keep(done, refused)
                raise
            except Exception as error:                # noqa: BLE001
                refused.append((path, str(error)))
                continue
            if path in self.merged and path not in again:
                again.append(path)
            done.append(path)
            if isinstance(answer, dict):
                note = answer.get('note') or note
        self._keep(done, refused)
        self._sayWhatCame(done, refused, note, again)
        return done

    def _keep(self, done, refused) -> None:
        self.merged += done
        self.refused += [{'path': path, 'reason': reason}
                         for path, reason in refused]


class WindowGmshActions:
    """The object the window registers for the API (see ``gm13_routes``)."""

    def __init__(self, view_provider, controller_provider, parent=None,
                 tell=None):
        self._view = view_provider
        self._controller = controller_provider
        self._filming = False
        self._tell = tell
        self.watch = WatchPattern(self._merge, parent, tell)

    # -- helpers ---------------------------------------------------------- #

    def _merge(self, path) -> dict:
        controller = self._controller()
        if controller is None:
            raise ValueError('open a project first')
        from foammesh.view.gmsh_workflow.shared_pick import follow_model

        try:
            return controller.open_model(path, 'merge')
        finally:
            follow_model()                               # DP-8682, DP-8589

    def _the_view(self):
        view = self._view()
        if view is None:
            raise ValueError('the window has no viewport')
        return view

    # -- Save as picture --------------------------------------------------- #

    #: DP-8712. The longest a picture asked for by a program waits.
    DRAWN_SECONDS = 600.0

    async def drawn(self) -> None:
        """Wait until every part of the view is drawn."""
        try:
            await asyncio.wait_for(being_drawn.settled(), self.DRAWN_SECONDS)
        except asyncio.TimeoutError:
            raise ValueError(being_drawn.STILL_DRAWING) from None

    def save_image(self, path, format_id, options) -> dict:
        return on_gui_thread(self._save_image, path, format_id,
                             dict(options or {}))

    async def saved_image(self, path, format_id, options) -> dict:
        """DP-8740. :meth:`save_image` for a caller that can wait: the view
        is read now, and a large drawing of it is written by a thread while
        the window goes on. It says what it does and what became of it."""
        tell = self._tell or (lambda _text: None)
        try:
            thread, end = on_gui_thread(self._start_image, path, format_id,
                                        dict(options or {}))
            if thread is not None:
                tell(QCoreApplication.translate(
                    'MainWindow', 'Saving {0}…').format(Path(path).name))
            answer = await asyncio.to_thread(end)
        except ValueError as error:
            tell(str(error))
            raise
        tell(' '.join(filter(None, (QCoreApplication.translate(
            'MainWindow', 'Wrote {0} ({1:,} bytes).').format(
                answer['path'], answer['bytes']), answer.get('note')))))
        return answer

    def _save_image(self, path, format_id, options) -> dict:
        return self._start_image(path, format_id, options)[1]()

    def _start_image(self, path, format_id, options) -> tuple:
        """Read the view for the picture: ``(thread, end)``. *thread* writes
        it, or is None; ``end()``, on any thread, waits for it and gives the
        answer once the file is in place."""
        from foammesh.rendering import image_formats as images, label_pass

        try:
            item = images.format_for(format_id)
        except images.ImageFormatError as error:
            raise ValueError(str(error)) from error
        if item.kind == 'movie':
            raise ValueError('MP4 is a movie; use Record')
        reason = images.refusal(item.id)
        if reason:
            raise ValueError(reason)
        view = self._the_view()
        target = Path(path)
        ensure_folder(target)
        scale = int(options.get('scale') or 2)
        includes = {'transparent': bool(options.get('transparent'))}
        notes, after = [], []
        part = Part(target)                                  # DP-7971
        pending = label_pass.deferred_writes()
        try:
            with pending:
                written = self._write(view, images, item, part.path, scale,
                                      includes, notes, after)
            if not written:
                raise ValueError(
                    'the viewport could not draw the picture now; '
                    'try again when it is not busy')
        except BaseException:
            pending.drop()
            for step in after:
                step(False)
            part.discard()
            raise
        name = part.named(str(written))
        thread = pending.start()

        def end() -> dict:
            if thread is not None:
                thread.join()
            failed = [error for _path, error in getattr(thread, 'failed', ())]
            try:
                for step in after:
                    step(not failed)
                if not failed:
                    part.place()
            finally:
                part.discard()
            if failed:
                raise ValueError(f'{Path(name).name} was not saved: '
                                 f'{failed[0]}') from failed[0]
            if not Path(name).is_file():
                raise ValueError(f'{Path(name).name} was not saved')
            answer = {'path': name, 'format': item.id,
                      'bytes': Path(name).stat().st_size}
            if any(notes):                  # what the format cannot hold
                answer['note'] = ' '.join(filter(None, notes))
            return answer
        return thread, end

    def _write(self, view, images, item, target, scale, includes, notes,
               after):
        """What is still to do once the files are there goes in *after*:
        ``step(good)``."""
        if item.id in ('PNG', 'JPEG', 'SVG', 'PDF', 'EPS', 'PS'):
            written = view.saveImage(images.file_named(target, item.id), item.id,
                                     scale=scale, includes=includes)
            notes.append(getattr(view, 'savedNote', ''))
            return written
        if item.id in images.RASTER_WRITERS:
            picture = view.grabImage(
                scale, transparent=bool(includes.get('transparent')))
            if picture is None:
                return None
            return images.write_raster(_buffer_of(picture), target, item.id)
        if item.id in images.VECTOR_TEXT:
            folder = tempfile.TemporaryDirectory()

            def turned(good):
                with folder:
                    if good:
                        images.write_vector_text(svg, target, item.id)
            after.append(turned)
            svg = view.saveImage(Path(folder.name) / 'view.svg', 'SVG',
                                 scale=scale, includes=includes)
            return images.file_named(target, item.id) if svg else None
        if item.id == 'TEX':
            tex, _picture = images.write_tex(view.renderWindow(), target,
                                             notes=notes)
            return tex
        raise ValueError(f'{item.id} cannot be written from the window')

    # -- Record ------------------------------------------------------------ #

    async def record_movie(self, path, options) -> dict:
        """Film one turn of the view and write it as MP4.

        DP-8015. The window draws one frame at a time and answers between
        them; ffmpeg is waited for on another thread. A window tells how far
        it is and has Cancel. It holds the page, so that nothing changes in
        the picture while it is filmed.
        """
        if self._filming:
            raise ValueError('A movie is being recorded already.')
        self._filming = True
        try:
            return await self._film(Path(path), dict(options or {}))
        finally:
            self._filming = False

    async def _film(self, target, options) -> dict:
        from foammesh.app import app
        from foammesh.core import viewport_state
        from foammesh.rendering import image_formats as images
        from widgets.progress_dialog import ProgressDialog

        reason = await asyncio.to_thread(images.movie_refusal)
        if reason:
            raise ValueError(reason)
        view = self._the_view()
        frames = int(options.get('frames') or 60)
        fps = float(options.get('fps') or 25.0)
        quality = int(options.get('quality') if options.get('quality')
                      is not None else 18)
        steps = viewport_state.orbit_frames(frames)
        ensure_folder(target)
        encoder = images.MovieEncoder()
        progress = ProgressDialog(
            app.window, QCoreApplication.translate(
                'WindowGmshActions', 'Record movie'),
            cancelable=True, autoCloseOnCancel=False, modal=True)
        progress.cancelClicked.connect(encoder.stop)
        camera = view.renderer().GetActiveCamera()
        before = type(camera)()
        before.DeepCopy(camera)
        progress.open()
        try:
            with tempfile.TemporaryDirectory() as folder:
                for index, step in enumerate(steps, 1):
                    progress.setLabelText(QCoreApplication.translate(
                        'WindowGmshActions', 'Frame {0} of {1}').format(
                            index, frames))
                    await asyncio.sleep(BETWEEN_FRAMES)
                    encoder.check()
                    camera.Azimuth(step.azimuth)
                    view.renderer().ResetCameraClippingRange()
                    # DP-8712. `encoder.check` raises once it is cancelled.
                    await being_drawn.settled(encoder.check)
                    name = Path(folder) / ('frame_%06d.png' % (index - 1))
                    if not view.saveScreenshot(name, scale=1):
                        raise ValueError('the viewport could not draw frame '
                                         '%d' % index)
                progress.setLabelText(QCoreApplication.translate(
                    'WindowGmshActions', 'Writing {0}').format(target.name))

                def write():
                    with whole(target) as part:              # DP-7971
                        made = images.encode_mp4(
                            str(Path(folder) / 'frame_%06d.png'), part.path,
                            fps, quality, runner=encoder.run)
                        encoder.check()
                        return part.named(str(made))

                written = await asyncio.to_thread(write)
        finally:
            encoder.stop()
            progress.close()
            progress.deleteLater()
            camera.DeepCopy(before)
            view.renderer().ResetCameraClippingRange()
            view.refresh()
        return {'path': str(written), 'frames': frames, 'fps': fps,
                'bytes': Path(written).stat().st_size}

    # -- Watch pattern ----------------------------------------------------- #

    def watch_start(self, pattern, interval) -> dict:
        return on_gui_thread(self.watch.start, pattern, interval)

    def watch_stop(self) -> dict:
        return on_gui_thread(self.watch.stop)

    def watch_status(self) -> dict:
        return self.watch.status()


def _buffer_of(image):
    """An (h, w, 4) uint8 array from a ``QImage``."""
    import numpy as np
    from PySide6.QtGui import QImage

    converted = image.convertToFormat(QImage.Format.Format_RGBA8888)
    width, height = converted.width(), converted.height()
    pointer = converted.constBits()
    array = np.frombuffer(pointer, dtype=np.uint8,
                          count=converted.sizeInBytes())
    stride = converted.bytesPerLine()
    return array.reshape(height, stride)[:, :width * 4].reshape(
        height, width, 4).copy()
