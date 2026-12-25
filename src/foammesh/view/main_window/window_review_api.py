"""More of the window's own controls for the local API (dialog review).

The dialog review of 2026-12-04 added controls the local API could not yet
reach. This module carries the window's side of their routes
(``core/facade/plan48/drw_routes.py``):

* the Close button of View > Camera > Camera pose... (``window.camera_pose``);
* the question shown when a project fails to open, with its Open another...,
  Start window and OK buttons (``application.window.open_error``). It comes
  with no case open, so it is reached through the application session, where
  :func:`register_application` puts an :class:`ApplicationWindowApi`.

Every method presses the widget's own button, so its own handler runs, and
answers what the widgets show afterwards.
"""
from __future__ import annotations

from foammesh.view.main_window.get_started_api import GetStartedMixin
from foammesh.view.main_window.resource_meters import ResourceMetersMixin
from foammesh.view.main_window.show_steps import ShowStepsMixin

#: The attribute of the facade's application session the window sets.
APPLICATION_ATTRIBUTE = 'desktop_window'

#: The project-open error box's answers, by the button each presses.
OPEN_ERROR_ANSWERS = ('another', 'start', 'ok')
_OPEN_ERROR_BUTTONS = {'another': 'openAnotherCase', 'start': 'openStartWindow'}


class WindowReviewMixin:
    """Camera pose; ``self.window`` is WindowApi's."""

    def _camera_pose_dialog(self):
        return self.window.__dict__.get('_cameraPoseDialog') \
            if hasattr(self.window, '__dict__') else None

    def camera_pose(self, action=None) -> dict:
        """The Camera pose window as shown; action open opens it as View >
        Camera > Camera pose... does, close presses its Close button."""
        from PySide6.QtWidgets import QPushButton
        if action not in (None, 'open', 'close'):
            raise ValueError('action is open or close')
        if action == 'open':
            from foammesh.view.main_window.camera_pose import show_camera_pose
            show_camera_pose(self.window)
        dialog = self._camera_pose_dialog()
        shown = dialog is not None and not dialog.isHidden()
        if action == 'close':
            if not shown:
                raise ValueError('the Camera pose window is not open')
            button = dialog.findChild(QPushButton, 'cameraPoseClose')
            button.click()
            shown = not dialog.isHidden()
        state = {'open': shown}
        if dialog is not None:
            pose = dialog.poseValue()
            state['pose'] = {name: getattr(pose, name) for name in
                             ('rx', 'ry', 'rz', 'tx', 'ty', 'tz', 'scale')}
            state['status'] = dialog._status.text()
        return state


class ApplicationWindowApi(GetStartedMixin, ResourceMetersMixin, ShowStepsMixin):
    """The window's controls that stand with no case open."""

    def __init__(self, window):
        self.window = window

    def _open_error_box(self):
        from PySide6.QtWidgets import QApplication, QMessageBox

        from foammesh.view.main_window.main_window import MainWindow
        found = list(self.window.findChildren(QMessageBox))
        found += [widget for widget in QApplication.topLevelWidgets()
                  if isinstance(widget, QMessageBox) and widget not in found]
        for box in found:
            if box.objectName() == MainWindow.OPEN_ERROR_BOX \
                    and not box.isHidden():
                return box
        return None

    @staticmethod
    def _buttons(box) -> dict:
        from PySide6.QtWidgets import QMessageBox
        buttons = {answer: next((b for b in box.buttons()
                                 if b.objectName() == name), None)
                   for answer, name in _OPEN_ERROR_BUTTONS.items()}
        buttons['ok'] = box.button(QMessageBox.StandardButton.Ok)
        return buttons

    def _opened(self, answer):
        """What the answer opened that is still showing: the folder picker
        (Open another...) or the Get started box."""
        name = {'another': '_dialog', 'start': '_startDialog'}.get(answer)
        widget = self.window.__dict__.get(name) if name else None
        try:
            showing = widget is not None and not widget.isHidden()
        except RuntimeError:                                # deleted
            showing = False
        if not showing:
            return None
        return 'folder_picker' if answer == 'another' else 'start_window'

    def open_error(self, answer=None) -> dict:
        """The project-open error question as shown; with *answer*, press
        that button (``another``, ``start`` or ``ok``) as a click does."""
        if answer is not None and answer not in OPEN_ERROR_ANSWERS:
            raise ValueError('answer is another, start or ok')
        box = self._open_error_box()
        if answer is not None:
            if box is None:
                raise LookupError('no project-open error is showing: there '
                                  'is no question to answer')
            button = self._buttons(box)[answer]
            if button is None:
                raise LookupError(f'the project-open error has no {answer} '
                                  'button')
            button.click()
            box = self._open_error_box()
        state = {'showing': box is not None}
        if box is not None:
            state.update({
                'title': box.windowTitle(), 'text': box.text(),
                'buttons': [{'answer': key, 'text': button.text(),
                             'default': button is box.defaultButton()}
                            for key, button in self._buttons(box).items()
                            if button is not None]})
        if answer is not None:
            state['answered'] = answer
            state['opened'] = self._opened(answer)
        return state


def register_application(window, application=None):
    """Put the window's application-level API on the facade's application
    session (the window's own facade unless *application* is given)."""
    if application is None:
        from foammesh.app import app
        facade = getattr(app, 'facade', None)
        application = getattr(facade, 'application', None)
    if application is None:
        return None
    api = ApplicationWindowApi(window)
    setattr(application, APPLICATION_ATTRIBUTE, api)
    return api
