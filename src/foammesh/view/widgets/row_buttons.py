"""DP-8988. A button that acts on the chosen row of a table.

With no row chosen, Remove and its like did nothing and said nothing. Such a
button is grey until a row is chosen, and says so when it is pointed at.
"""
from __future__ import annotations

from PySide6.QtCore import QCoreApplication

CHOOSE_A_ROW = 'Choose a row of the table first'


def offer_with_row(button, chosen: bool) -> None:
    """*button* works on a chosen row: grey, with the reason, without one."""
    button.setEnabled(bool(chosen))
    button.setToolTip('' if chosen else QCoreApplication.translate(
        'RowButtons', CHOOSE_A_ROW))
