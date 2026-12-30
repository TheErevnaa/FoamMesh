"""The small dialogs of the Gmsh File entries (Plan 48 GM11b).

Each gives ``then`` what the person chose, or ``None`` when they cancelled;
the entries then run the same :class:`window_actions.WindowGmshActions` method
the local API does, so a dialog adds no behaviour of its own. Plan 50 IP19:
each opens without a nested event loop.
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QLabel, QLineEdit, QMessageBox,
)

from foammesh.core.gmsh.import_formats import WATCH_EXAMPLE
from foammesh.view.theming.metrics import CompactDoubleSpinBox, unit_cell
from widgets import async_dialog, async_message_box as messages


def ask_watch(parent, pattern: str = '', interval: float = 1.0, *, then):
    """File > Watch pattern: ``then((pattern, seconds))`` or ``then(None)``."""
    dialog = QDialog(parent)
    dialog.setObjectName('gmshWatchDialog')
    dialog.setWindowTitle(dialog.tr('Watch pattern'))
    form = QFormLayout(dialog)
    note = QLabel(dialog.tr(
        'Merge the files that match a pattern when one appears or is '
        'written again.'), dialog)
    note.setWordWrap(True)
    form.addRow(note)
    edit = QLineEdit(pattern, dialog)
    edit.setObjectName('gmshWatchPattern')
    edit.setPlaceholderText(WATCH_EXAMPLE)
    form.addRow(dialog.tr('Pattern'), edit)
    seconds = CompactDoubleSpinBox(dialog)
    seconds.setObjectName('gmshWatchInterval')
    seconds.setRange(0.2, 3600.0)
    seconds.setDecimals(1)
    seconds.setValue(interval)
    form.addRow(dialog.tr('Check every'), unit_cell(seconds, 's'))
    buttons = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok
        | QDialogButtonBox.StandardButton.Cancel, dialog)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    form.addRow(buttons)
    async_dialog.openDialog(dialog, lambda result: then(
        (edit.text().strip(), seconds.value())
        if result == QDialog.DialogCode.Accepted else None))


def picture_filter() -> str:
    """The Save as picture file filter, one entry per format written here."""
    from foammesh.rendering import image_formats as images

    entries = [f'{row["label"]} (*{row["suffix"]})'
               for row in images.listing()
               if row['available'] and row['kind'] != 'movie']
    return ';;'.join(entries)


def ask_picture(parent, *, then):
    """File > Save as picture: ``then((path, format id))`` or ``then(None)``."""
    from foammesh.rendering import image_formats as images

    def chosen_file(name, chosen):
        if not name:
            then(None)
            return
        for row in images.listing():
            if chosen.startswith(row['label'] + ' '):
                chosen_format(name, row['id'])
                return
        suffix = name.rsplit('.', 1)[-1] if '.' in name else 'png'
        chosen_format(name, images.format_for(suffix).id)

    def chosen_format(name, format_id):
        # DP-9548. The file window asked about the name it gives back; a file
        # with the ending of the format may be another one that is there.
        written = images.file_named(name, format_id)
        if written == Path(name) or not written.exists():
            then((str(written), format_id))
            return
        yes = QMessageBox.StandardButton.Yes
        no = QMessageBox.StandardButton.No
        messages.askQuestion(
            parent, parent.tr('Save as picture'),
            parent.tr('{0} is already there. Replace it?').format(
                written.name), yes | no, no,
            then=lambda answer: then(
                (str(written), format_id) if answer == yes else None))

    async_dialog.getSaveFileName(
        parent, parent.tr('Save as picture'), 'view.png', picture_filter(),
        then=chosen_file)


def ask_movie(parent, *, then):
    """File > Record: ``then(the MP4 path)`` or ``then(None)``."""
    async_dialog.getSaveFileName(
        parent, parent.tr('Record a movie'), 'view.mp4',
        parent.tr('MP4 movie (*.mp4)'),
        then=lambda name, _chosen: then(name or None))
