"""DP-7759. Unsaved work a stopped session left, for a caller without a window.

The window asks a person who opens such a case: recover the work, or discard
it. A connected program and the command line were told of it and had no way to
answer. They answer with the word they open the case with: ``recover`` or
``discard``. Without one a project file with a working folder left from before
is refused, and a case folder opens as it was saved with its unsaved changes
still waiting. Nothing is ever discarded without that word.
"""
from __future__ import annotations

import logging

from foammesh.core.project import typed_file

from .errors import PreconditionFailedError, ValidationFailedError

logger = logging.getLogger(__name__)

RECOVER, DISCARD = 'recover', 'discard'
CHOICES = (RECOVER, DISCARD)


def checked(choice) -> str | None:
    if choice is None or choice in CHOICES:
        return choice
    raise ValidationFailedError(
        'leftover is recover, discard or left out',
        details={'leftover': str(choice)})


def _reason(error) -> str:
    to_message = getattr(error, 'toMessage', None)
    return (getattr(error, 'sentence', None) or getattr(error, 'message', None)
            or (to_message() if callable(to_message) else str(error)))


def _with_way_in(error) -> str:
    """DP-9139. The refusal of a file another has open, with the fields that
    open it all the same."""
    if error.code != 'open_elsewhere':
        return error.message
    take = (', or take_over set to true when FoamMesh there is no longer '
            'running' if error.details.get('can_take_over') else '')
    return (f'{error.message} Open it with read_only set to true to read it '
            f'and save it as another file{take}.')


def open_file(path, choice: str | None = None, *, read_only: bool = False,
              take_over: bool = False):
    """Open the project file *path*: its ``FileSession``, and what became of
    the work left from an earlier session (None when there was none)."""
    from foammesh.core.case import project_file as pf
    from foammesh.core.case import project_files
    how = {'read_only': read_only, 'take_over': take_over}
    try:
        return project_files.open_file(path, **how), None
    except pf.ProjectFileError as error:
        if error.code != 'leftover_working_folder':
            raise PreconditionFailedError(
                _with_way_in(error), details={
                    **error.details, 'path': str(path),
                    'code': error.code}) from error
        newer = bool(error.details.get('file_is_newer'))
        if choice is None:
            raise PreconditionFailedError(
                f'{error.message} Open it with leftover set to "recover" or '
                f'"discard".', details={
                    'path': str(path), 'code': error.code,
                    'leftover': list(CHOICES), 'file_is_newer': newer,
                    'folder_has_no_mesh': bool(
                        error.details.get('folder_has_no_mesh'))}) from error
    try:
        if choice == DISCARD:
            return (project_files.open_file(path, leftover=pf.LEFTOVER_DISCARD,
                                            **how),
                    {'state': 'discarded', 'project_file': str(path)})
        return _recover(path, newer, how)
    except pf.ProjectFileError as error:
        raise PreconditionFailedError(_with_way_in(error), details={
            **error.details, 'path': str(path),
            'code': error.code}) from error


def _recover(path, newer: bool, how=None):
    """The folder left from before becomes the case, with every change of the
    stopped session in it. Its file stays the last save until somebody saves
    (DP-8170). With *newer* (the file was changed since) the work goes into
    the next version beside it, as the window does. When that is not possible
    no file is written and the folder stays."""
    from foammesh.core.case import project_file as pf
    from foammesh.core.case import project_files
    from foammesh.core.case.open_check import check_case_opens
    held = project_files.open_file(path, leftover=pf.LEFTOVER_ADOPT,
                                   **(how or {}))
    held.work_recovered()
    note = {'state': 'recovered', 'project_file': str(held.path)}
    try:
        check_case_opens(held.working)
        note.update(restore_changes(held.working))
        if not newer:
            return held, {**note, **still_unsaved(held)}
        beside = project_files.next_beside(held.path)
        held.save_beside(beside)
    except Exception as error:  # noqa: BLE001 - said, and the folder stays
        held.close(save=False, remove=False)
        raise PreconditionFailedError(
            f'The work left from an earlier session was not recovered: '
            f'{_reason(error)} The file was not changed.', details={
                'path': str(path),
                'code': getattr(error, 'code', None) or 'not_recovered'}
        ) from error
    typed = typed_file.left_in(held.working)                    # DP-7949
    held.close(save=False, remove=True)
    opened = project_files.open_file(beside)
    typed_file.carry(typed, opened.working)
    return opened, {**note, 'project_file': str(beside)}


def still_unsaved(held) -> dict:
    """``not_saved``: that the file of *held* lacks the recovered work."""
    return {'not_saved': (
        f'{held.path.name} is as it was last saved. Save the case to keep '
        f'the recovered work in it.')} if held.unsaved() else {}


def restore_changes(folder) -> dict:
    """Put into the case at *folder* what the stopped session had not
    written into it yet: ``{changes}``, their number, and ``left_out``, the
    values another change since then kept out, when there are any.
    ``typed_unreadable``: what was typed and not stored could not be read."""
    from .session import CaseSession
    session = CaseSession.open(folder, read_only_on_lock=False)
    try:
        # Said here: this open has set the damaged file aside.
        found = {'typed_unreadable': True} if getattr(
            session.autosave, 'typed', None) is not None \
            and session.autosave.typed.unreadable else {}
        if not _offered(session):
            return {'changes': 0, **found}
        offer = session.autosave.pending_recovery()
        found['changes'] = session.autosave.restore()
        session.save_state()
        if offer.left_out:
            found['left_out'] = list(offer.left_out)
        return found
    finally:
        session.close(save=False)


def _offered(session) -> int:
    autosave = getattr(session, 'autosave', None)
    offer = autosave.pending_recovery() if autosave is not None else None
    return 0 if offer is None else offer.count


def typed_offer(autosave) -> dict:
    """DP-7949. What a stopped session's pages held and the case does not."""
    return getattr(getattr(autosave, 'typed', None), 'offered', None) or {}


def answer(session, choice: str | None, note: dict | None = None):
    """Answer the unsaved changes that wait in an opened case, and say what
    became of them: ``{state, changes, …}``, or None when nothing was left.
    A value typed on a page of the window has no page to come back to here:
    it is named among the ``left_out`` (DP-7949)."""
    autosave = getattr(session, 'autosave', None)
    typed = typed_offer(autosave)
    count = _offered(session) + len(typed_file.entries(typed))
    if not count:
        return note
    if choice is None:
        return {**(note or {}), 'state': 'waiting', 'changes': count}
    if choice == DISCARD:
        autosave.discard_recovery()
        if typed:
            autosave.typed.settle()
        from .mesher_results import steps_of_the_mesh
        steps_of_the_mesh(session)
        return {**(note or {}), 'state': 'discarded', 'changes': count}
    offer = autosave.pending_recovery()
    autosave.restore()
    found = {**(note or {}), 'state': 'recovered',
             'changes': count + (note or {}).get('changes', 0)}
    left_out = [*(offer.left_out if offer is not None else ()),
                *typed_file.lines(typed)]
    if left_out:
        found['left_out'] = left_out
    if typed:
        autosave.typed.settle()
    return found


__all__ = ['CHOICES', 'DISCARD', 'RECOVER', 'answer', 'checked', 'open_file',
           'restore_changes', 'still_unsaved']
