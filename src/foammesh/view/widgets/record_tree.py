"""Records as a tree a person reads: headings, values, no JSON punctuation.

DP-7051 (GUI audit 2026-12-15). *Details...* on Preparation opened 800 to
1,400 words of raw JSON. The same records are shown here as a two-column
tree: a nested record is a heading that opens, a list of numbers is one
line of rounded numbers, a list of records is one heading per item, named
by the item's own name where it has one. The raw text stays one tab away.
"""
from __future__ import annotations

from pathlib import PureWindowsPath

from PySide6.QtWidgets import QHeaderView, QTreeWidget, QTreeWidgetItem

#: Keys an item of a list is named by, first found wins.
_NAME_KEYS = ('name', 'label', 'patch', 'geometry_name', 'kind', 'id',
              'geometry_id')


def heading(key) -> str:
    """``artifact_format`` -> ``Artifact format``."""
    text = str(key).replace('_', ' ').strip()
    return text[:1].upper() + text[1:] if text else str(key)


def value_text(value) -> str:
    """One value as words: numbers rounded, paths by their file name."""
    if value is None:
        return '—'
    if isinstance(value, bool):
        return 'yes' if value else 'no'
    if isinstance(value, float):
        return f'{value:.6g}'
    if isinstance(value, int):
        return f'{value:,}'
    text = str(value)
    if ('\\' in text or '/' in text) and len(text) > 48:
        name = PureWindowsPath(text).name
        if name:
            return '…' + name
    return text


def _scalar(value) -> bool:
    return not isinstance(value, (dict, list, tuple))


def _item_name(index: int, item) -> str:
    if isinstance(item, dict):
        for key in _NAME_KEYS:
            if item.get(key) not in (None, ''):
                return value_text(item[key])
    return f'#{index + 1}'


def _add(parent, key, value) -> QTreeWidgetItem:
    node = QTreeWidgetItem(parent)
    node.setText(0, heading(key))
    if isinstance(value, dict):
        node.setText(1, '' if value else '—')
        for child_key in value:
            _add(node, child_key, value[child_key])
    elif isinstance(value, (list, tuple)):
        if not value:
            node.setText(1, 'none')
        elif all(_scalar(item) for item in value):
            node.setText(1, ', '.join(value_text(item) for item in value))
        else:
            node.setText(1, f'{len(value):,} items')
            for index, item in enumerate(value):
                child = QTreeWidgetItem(node)
                child.setText(0, _item_name(index, item))
                if isinstance(item, dict):
                    for child_key in item:
                        _add(child, child_key, item[child_key])
                else:
                    child.setText(1, value_text(item))
    else:
        node.setText(1, value_text(value))
    full = str(value) if _scalar(value) else ''
    if full and full != node.text(1):
        node.setToolTip(1, full)
    return node


def record_tree(records: dict, parent=None) -> QTreeWidget:
    """A tree of ``records``; its top level open, everything else closed."""
    tree = QTreeWidget(parent)
    tree.setColumnCount(2)
    tree.setHeaderLabels(['Item', 'Value'])
    tree.setUniformRowHeights(True)
    tree.setAlternatingRowColors(True)
    for key in records:
        node = _add(tree, key, records[key])
        node.setExpanded(True)
    header = tree.header()
    header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
    header.setStretchLastSection(True)
    return tree


__all__ = ['heading', 'record_tree', 'value_text']
