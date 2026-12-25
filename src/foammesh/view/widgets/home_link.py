"""Plan 54 W5 (rule 2): a value shown away from its home, with the way there.

Plan 54 section 4.4, rule 2: "A thing is set in exactly one step ... Other
steps show it read-only with a link to where it is set." A :class:`HomeLink`
is that row: a caption, the value as plain read-only words, and a text link
that opens the value's home.

The link is a navigation control, nothing more: it changes no value. Its
object name starts with :data:`LINK_PREFIX`, which is what the local API's
``window.navigate`` with ``kind: button`` presses (``window_api.py``), so a
client opens the home exactly as the link does. :meth:`HomeLink.readout` is
what the step's own read answers about it.
"""
from __future__ import annotations

from typing import Callable

from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from foammesh.view.widgets.link_button import as_link

#: The object name of every home link starts with this (``window.navigate``
#: presses only these and the Gmsh tools' own ``gmshTools_`` links).
LINK_PREFIX = 'homeLink_'


class HomeLink(QWidget):
    """``Caption  value  Link…``: the value read-only, the link to its home."""

    def __init__(self, parent: QWidget, name: str, *, caption: str,
                 link: str, tip: str, value: Callable[[], str],
                 opener: Callable[[], object]) -> None:
        super().__init__(parent)
        self.setObjectName(f'{name}Row')
        self._source = value
        self._opener = opener
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self._caption = QLabel(caption, self)
        self._caption.setObjectName(f'{name}Caption')
        row.addWidget(self._caption)
        self._value = QLabel('', self)
        self._value.setObjectName(f'{name}Value')
        self._value.setWordWrap(True)
        self._value.setAccessibleName(caption)
        self._value.setAccessibleDescription(tip)
        self._caption.setBuddy(self._value)
        row.addWidget(self._value, 1)
        self._link = as_link(QPushButton(link, self))
        self._link.setObjectName(LINK_PREFIX + name)
        # DP-8007. It opens a place and changes nothing: live on a locked step.
        self._link.setProperty('foammeshLiveWhenLocked', True)
        self._link.setToolTip(tip)
        self._link.setAccessibleName(link.rstrip('…').rstrip('.'))
        self._link.setAccessibleDescription(tip)
        self._link.clicked.connect(lambda _checked=False: self.openHome())
        row.addWidget(self._link)
        self.refreshValue()

    @property
    def link(self) -> QPushButton:
        return self._link

    def value(self) -> str:
        return self._value.text()

    def refreshValue(self) -> str:
        """Read the value again from its home; it is shown, never edited."""
        try:
            text = str(self._source() or '')
        except Exception:                                    # noqa: BLE001
            text = ''
        self._value.setText(text)
        self.setVisible(bool(text))
        return text

    def openHome(self) -> bool:
        """What the link does: open the place the value is set."""
        try:
            return self._opener() is not None
        except Exception:                                    # noqa: BLE001
            return False

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.refreshValue()

    def readout(self) -> dict:
        return {'caption': self._caption.text(), 'value': self.value(),
                'link': self._link.text(),
                'link_object_name': self._link.objectName(),
                'tip': self._link.toolTip(),
                'shown': not self.isHidden(),
                'read_only': True}


def _window():
    from foammesh.app import app
    return getattr(app, 'window', None)


def mesh_settings_text() -> str:
    """The header's words, as the step bar shows them: target · mesher ·
    size, then the cores (``OpenFOAM · Gmsh · Medium · 4 cores``)."""
    window = _window()
    reader = getattr(window, 'meshSettingsHeader', None)
    header = reader() if callable(reader) else None
    if header is None:
        return ''
    from foammesh.view.main_window.mesh_settings_header import ARROW, DOT
    parts = [str(header.routeText() or '').strip(),
             str(header.coresText() or '').replace(ARROW, '').strip()]
    if not parts[0]:
        return ''
    return DOT.join(part for part in parts if part)


def open_mesh_settings():
    """Open Mesh settings…, the home of target, mesher, size and cores."""
    window = _window()
    show = getattr(window, 'showMeshSettings', None)
    return show() if callable(show) else None


def mesh_settings_link(parent: QWidget, name: str) -> HomeLink:
    """The row a step shows target, mesher and cores on (Plan 54 rule 2)."""
    link = HomeLink(
        parent, name, caption=parent.tr('Runs with'),
        link=parent.tr('Mesh settings…'),
        tip=parent.tr('Target, mesher and cores are set in Mesh settings, '
                      'from the header at the right of the step bar. Press '
                      'to open it.'),
        value=mesh_settings_text, opener=open_mesh_settings)
    window = _window()
    reader = getattr(window, 'meshSettingsHeader', None)
    header = reader() if callable(reader) else None
    changed = getattr(header, 'resourcesChanged', None)
    if changed is not None:
        changed.connect(link.refreshValue)
    return link
