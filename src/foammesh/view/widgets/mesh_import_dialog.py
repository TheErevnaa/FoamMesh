"""Load Mesh format chooser with the §13.4 visible-disabled availability policy."""
from __future__ import annotations

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QDialogButtonBox, QLabel, QListWidget,
    QListWidgetItem, QStyle, QStyledItemDelegate, QStyleOptionViewItem,
    QVBoxLayout,
)

from foammesh.core.import_export import MeshImportEntry

#: DP-6597 (dialog review 2026-12-04). One format per standard row. The theme
#: padded each row to about 32 px, so eight and a half formats showed and the
#: ninth was cut through the middle.
ROW_HEIGHT = 24
#: The item role holding a row's maturity tag ("Stable" / "Experimental").
TAG_ROLE = Qt.ItemDataRole.UserRole + 1


class _TaggedRowDelegate(QStyledItemDelegate):
    """A row of the standard height with a muted tag at its right end.

    DP-6597. The maturity was written into every row ("Native ... — Stable")
    and again under the list. It is now a tag at the right of its own row,
    in the muted caption colour, and nowhere else.
    """

    def sizeHint(self, option, index):  # noqa: N802
        size = super().sizeHint(option, index)
        return QSize(size.width(), ROW_HEIGHT)

    def paint(self, painter, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        tag = index.data(TAG_ROLE) or ''
        text = opt.text
        opt.text = ''
        widget = opt.widget
        style = widget.style() if widget is not None else None
        if style is not None:
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt,
                              painter, widget)
        rect = opt.rect.adjusted(6, 0, -6, 0)
        metrics = opt.fontMetrics
        tagWidth = metrics.horizontalAdvance(tag) if tag else 0
        enabled = bool(opt.state & QStyle.StateFlag.State_Enabled)
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        group = (QPalette.ColorGroup.Normal if enabled
                 else QPalette.ColorGroup.Disabled)
        painter.save()
        painter.setFont(opt.font)
        painter.setPen(opt.palette.color(
            group, QPalette.ColorRole.HighlightedText if selected
            else QPalette.ColorRole.Text))
        textRect = QRect(rect)
        if tag:
            textRect.setRight(rect.right() - tagWidth - 12)
        painter.drawText(
            textRect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            metrics.elidedText(text, Qt.TextElideMode.ElideRight,
                               textRect.width()))
        if tag:
            painter.setPen(opt.palette.color(
                group, QPalette.ColorRole.HighlightedText if selected
                else QPalette.ColorRole.PlaceholderText))
            painter.drawText(
                rect, int(Qt.AlignmentFlag.AlignRight
                          | Qt.AlignmentFlag.AlignVCenter), tag)
        painter.restore()


class MeshImportDialog(QDialog):
    """Every mesh import format stays visible; absent converters are disabled
    with the exact capability reason, so nothing unavailable looks runnable."""

    def __init__(self, entries: tuple[MeshImportEntry, ...], parent=None):
        super().__init__(parent)
        self._entries = tuple(entries)
        self.setWindowTitle(self.tr('Load mesh'))
        layout = QVBoxLayout(self)
        self._list = QListWidget()
        self._list.setObjectName('meshFormats')
        self._list.setUniformItemSizes(True)
        self._list.setItemDelegate(_TaggedRowDelegate(self._list))
        self._list.setVerticalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for entry in self._entries:
            maturity = self.maturityText(entry)
            item = QListWidgetItem(entry.label)
            item.setData(Qt.ItemDataRole.UserRole, entry.entry_id)
            item.setData(TAG_ROLE, maturity)
            item.setData(Qt.ItemDataRole.AccessibleTextRole,
                         f'{entry.label}, {maturity}')
            if not entry.available:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
                item.setToolTip(entry.reason)
            self._list.addItem(item)
        # DP-6597. Tall enough for every format at once: whole rows, no
        # scroll bar, nothing cut through the middle.
        frame = 2 * self._list.frameWidth()
        self._list.setMinimumHeight(
            ROW_HEIGHT * max(len(self._entries), 1) + frame + 2)
        layout.addWidget(self._list)
        self._details = QLabel()
        self._details.setObjectName('meshFormatDetails')
        self._details.setWordWrap(True)
        self._details.setProperty('foammeshTone', 'secondary')
        layout.addWidget(self._details)
        # DP-9115, DP-9137: said before the mesh is loaded, not found after
        limits = QLabel(self.tr(
            'SU2 (.su2) files cannot be imported. A mesh loaded here cannot '
            'be exported again.'))
        limits.setObjectName('meshImportLimits')
        limits.setWordWrap(True)
        limits.setProperty('foammeshTone', 'secondary')
        layout.addWidget(limits)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self._ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._ok.setText(self.tr('Load'))
        self._ok.setEnabled(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._list.currentRowChanged.connect(self._selectionChanged)
        self.resize(480, self.sizeHint().height())

    def maturityText(self, entry: MeshImportEntry) -> str:
        return (self.tr('Stable') if entry.maturity == 'stable'
                else self.tr('Experimental'))

    def _selectionChanged(self, row: int):
        entry = self._entries[row] if 0 <= row < len(self._entries) else None
        available = entry is not None and entry.available
        self._ok.setEnabled(available)
        if entry is None:
            details = ''
        else:
            # DP-6597. The maturity is the row's own tag; this line keeps the
            # provider and, for a format that cannot run, why not.
            lines = []
            if entry.provider:
                lines.append(self.tr('Provider: {0}').format(entry.provider))
            if entry.reason:
                lines.append(entry.reason)
            details = '\n'.join(lines)
        self._details.setText(details)

    def selected_entry(self) -> MeshImportEntry | None:
        row = self._list.currentRow()
        if 0 <= row < len(self._entries) and self._entries[row].available:
            return self._entries[row]
        return None
