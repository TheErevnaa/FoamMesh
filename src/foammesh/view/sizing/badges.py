"""A ``*`` beside every control the size field has proposed a value for.

Plan 47 SZ11: it was the text 'field: 4'; the number in the field says it.

Plan 41 GN25c (section 4.8.2). The proposals live in
``foammesh/sizing/proposals.json`` and are read through the facade
(``sizing.proposals.get``). A scalar control gets its badge on the page's own
editor; a control inside a collection row's editor gets a note under it that
follows the row being edited.
"""
from __future__ import annotations

import re

from PySide6.QtWidgets import QLabel

from foammesh.view.facade_client import query

_SAFE = re.compile(r'[^A-Za-z0-9_.-]+')
ROW_BADGE_NAME = 'fieldRowBadge'
#: DP-6676. The column a row is named by: a snappy group, a Gmsh size row.
NAME_KEYS = ('group_name', 'name')


def safe_key(name) -> str:
    return _SAFE.sub('_', str(name).strip()).strip('_') or 'surface'


def read_marks(client) -> tuple:
    """``({target: badge text}, {target: tooltip})`` of the marked values.

    DP-6676. A value a FoamCAD model filled carries the same ``*`` as one
    FoamMesh's sizing proposed; its tooltip says where it came from. A target
    with no tooltip of its own keeps the sizing one.
    """
    if client is None:
        return {}, {}
    try:
        result = query(client, 'sizing.proposals.get', {'badges_only': True})
    except Exception:                                        # noqa: BLE001
        return {}, {}
    payload = getattr(result, 'payload', None)
    if not isinstance(payload, dict):
        return {}, {}
    found = payload.get('badges')
    tips = payload.get('tips')
    return (dict(found) if isinstance(found, dict) else {},
            dict(tips) if isinstance(tips, dict) else {})


def read_badges(client) -> dict:
    """``{target: badge text}`` of the proposals still owned by the field."""
    return read_marks(client)[0]


def apply_to_editors(editors: dict, badges: dict,
                     tips: dict | None = None) -> int:
    """Set the badge on each scalar editor; returns how many show one."""
    shown = 0
    tips = tips or {}
    for field_id, editor in editors.items():
        setter = getattr(editor, 'setFieldBadge', None)
        if setter is None:
            continue
        text = badges.get(field_id, '')
        tip = tips.get(field_id, '') if text else ''
        if tip:
            setter(text, tip)
        else:
            setter(text)
        shown += 1 if text else 0
    return shown


def apply_to_page(page) -> int:
    """Badge the scalar controls of a task page and its collection panels."""
    editors = getattr(page, '_editors', None)
    client = getattr(page, '_client', None)
    if client is None or (not editors and not getattr(
            page, 'sizingBadgePanels', None)):
        return 0
    badges, tips = read_marks(client)
    shown = apply_to_editors(editors or {}, badges, tips)
    panels = list(getattr(page, '_panels', ()) or ())
    extra = getattr(page, 'sizingBadgePanels', None)
    if callable(extra):
        panels += list(extra() or ())
    for panel in panels:
        attach_row_badges(panel, badges, tips)
    return shown


# -- collection rows ----------------------------------------------------------- #

def element_of(editor, collection_id: str) -> str:
    """``surfaceRefinement.minimumLevel`` for the editor of that column."""
    path = str(getattr(editor.descriptor, 'storage_path', '') or '')
    marker = '/{id}/'
    if marker not in path:
        return ''
    return path.split(marker, 1)[1].replace('/', '.')


class RowBadgeLabel(QLabel):
    """The badge for one column of the row being edited."""

    def __init__(self, panel, key: str, parent=None):
        super().__init__(parent)
        self._panel = panel
        self._key = key
        self.setObjectName(ROW_BADGE_NAME)
        self.setProperty('foammeshStatus', 'info')
        self.setWordWrap(True)
        self._badges: dict = {}
        self._tips: dict = {}
        self.refresh()

    def setBadges(self, badges: dict, tips: dict | None = None) -> None:
        self._badges = dict(badges)
        self._tips = dict(tips or {})
        self.refresh()

    def followRow(self) -> None:
        """The editor holds another row now: say that row's mark (DP-6676)."""
        self.refresh()

    def target(self) -> str:
        editor = self._panel.editor(self._key)
        name_editor = next(
            (found for found in map(self._panel.editor, NAME_KEYS)
             if found is not None), None)
        if editor is None or name_editor is None:
            return ''
        element = element_of(editor, self._panel.collection_id)
        name = name_editor.value()
        if not element or not str(name or '').strip():
            return ''
        return f'{self._panel.collection_id}[{safe_key(name)}].{element}'

    def refresh(self) -> str:
        """The row's ``*`` (Plan 47 SZ11); the rule stays in ``detail``."""
        from foammesh.view.workflow_controls.field_widgets import (
            PROPOSED_MARK, PROPOSED_TIP)
        target = self.target()
        text = self._badges.get(target, '')
        tip = (self._tips.get(target) or PROPOSED_TIP) if text else ''
        self.detail = text
        self.setText(PROPOSED_MARK if text else '')
        self.setToolTip(tip)
        self.setAccessibleName(tip)
        self.setVisible(bool(text))
        return text

    def showEvent(self, event):                              # noqa: N802
        self.refresh()
        super().showEvent(event)


def attach_row_badges(panel, badges: dict, tips: dict | None = None) -> int:
    """A badge note under every column of *panel*'s row editor that the
    field has proposed for some row. Returns the notes attached."""
    if not all(hasattr(panel, name) for name in (
            'collection_id', 'editor', 'editorHost', 'addAnnotation')):
        return 0
    labels = getattr(panel, '_fieldRowBadges', None)
    if labels is None:
        labels = {}
        panel._fieldRowBadges = labels
    prefix = f'{panel.collection_id}['
    wanted = {target for target in badges if target.startswith(prefix)}
    for key in tuple(getattr(panel, '_editors', {})):
        if key in labels or key in NAME_KEYS:
            continue
        editor = panel.editor(key)
        element = element_of(editor, panel.collection_id) if editor else ''
        if not element or not any(
                target.endswith('].' + element) for target in wanted):
            continue
        label = RowBadgeLabel(panel, key, panel.editorHost())
        panel.addAnnotation(key, label)
        labels[key] = label
    for label in labels.values():
        label.setBadges(badges, tips)
    return len(labels)
