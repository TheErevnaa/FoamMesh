"""DP-7596. Filling a table that is on screen.

A column sized to its contents is measured again, over all its rows, for
every cell that is set while the table is painted. MEASURED on the list of
poor cells: 210 rows took 5 s to fill again, 1000 rows 112 s, with the window
standing still. Within :func:`filling` the columns keep the width they have,
and are measured once at its end.
"""
from contextlib import contextmanager

from PySide6.QtWidgets import QHeaderView, QTableView


@contextmanager
def filling(view):
    """Set the cells of *view*, a table or a tree, within this."""
    header = (view.horizontalHeader() if isinstance(view, QTableView)
              else view.header())
    contents = QHeaderView.ResizeMode.ResizeToContents
    held = [section for section in range(header.count())
            if header.sectionResizeMode(section) == contents]
    for section in held:
        header.setSectionResizeMode(section, QHeaderView.ResizeMode.Fixed)
    try:
        yield view
    finally:
        for section in held:
            header.setSectionResizeMode(section, contents)


__all__ = ['filling']
