"""The name column of a narrow table (DP-8950)."""
from __future__ import annotations

from PySide6.QtWidgets import QHeaderView, QTableWidget

#: The most of the table a long name takes; its tooltip has the rest.
WIDEST = 0.6


def fit_name_column(table: QTableWidget, column: int = 0) -> None:
    """Give *column* what the others leave, and never less than its names.

    A stretched column alone falls to nothing when the numbers beside it fill
    a settings column, and ``fluid_1`` read ``fl...``. The table scrolls
    sideways instead.
    """
    header = table.horizontalHeader()
    room = table.viewport().width()
    others = sum(header.sectionSize(other) if header.sectionResizeMode(other)
                 != QHeaderView.ResizeMode.ResizeToContents
                 else max(header.sectionSizeHint(other),
                          table.sizeHintForColumn(other),
                          header.minimumSectionSize())
                 for other in range(table.columnCount())
                 if other != column and not table.isColumnHidden(other))
    needed = max(min(table.sizeHintForColumn(column), int(WIDEST * room)),
                 header.sectionSizeHint(column))
    if room - others >= needed:
        header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
    else:
        header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
        header.resizeSection(column, needed)


__all__ = ['fit_name_column']
