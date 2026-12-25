"""What is typed on the pages and not stored, kept for a crash (DP-7949).

``TypedKeeper`` writes down every second and a half what the pages and open
table forms hold and the case does not (``core/project/typed_file.py``).
After a crash :func:`put_back` types it in again: the values are on their
pages as unsaved edits, nothing is stored, and what has no place any more is
answered by name.
"""
from __future__ import annotations

import logging
from enum import Enum

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QApplication, QLineEdit

from foammesh.view.workflow_controls.child_controls import (
    ChildControlPanel, _field_label)
from foammesh.view.workflow_controls.list_edits import (
    StoredListEdit, merge_rows)
from foammesh.view.workflow_controls.save_refusal import _title
from foammesh.view.workflow_controls.typed_edits import _alike

logger = logging.getLogger(__name__)

#: How often what is typed is written down.
EVERY_MS = 1500

GEOMETRY, PREPARATION = '@geometry', '@preparation'


def _plain(value):
    """*value* as the file gives it back."""
    if isinstance(value, Enum):
        return _plain(value.value)
    if isinstance(value, dict):
        return {str(key): _plain(one) for key, one in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted(_plain(one) for one in value)
    if isinstance(value, (list, tuple)):
        return [_plain(one) for one in value]
    return (value if value is None or isinstance(value, (bool, int, float, str))
            else str(value))


def _same(left, right) -> bool:
    left, right = _plain(left), _plain(right)
    return left == right or _alike(left, right)


# --------------------------------------------------------------------------- #
# The pages, and what of them holds typed values
# --------------------------------------------------------------------------- #

def _surfaces(window) -> list:
    """``(page id, title, page)`` of every page that exists; builds none."""
    from foammesh.view.main_window.engine_branch import (
        _built_pages, _page_title)
    from foammesh.db.configurations_schema import Step
    steps = window._stepManager
    view = getattr(getattr(steps, '_methodBranch', None), 'branch', None)
    found = [(str(task), _page_title(page, view) or str(task), page)
             for task, page in (_built_pages(view) if view is not None else ())
             if page is not None]
    repair = steps._pages.get(Step.GEOMETRY_REPAIR)
    healing = getattr(repair, 'healingPanel', lambda: None)()
    if healing is not None:
        found.append((PREPARATION, steps._numberedPageTitle(repair), healing))
    geometry = steps._pages.get(Step.GEOMETRY)
    if geometry is not None:
        found.append((GEOMETRY, steps._numberedPageTitle(geometry), geometry))
    return found


def _page(window, page_id: str):
    """The page of that id, built when it was not yet; None without one."""
    if not page_id.startswith('@'):
        branch = getattr(window._stepManager._methodBranch, 'branch', None)
        pages = getattr(branch, '_pages', None)
        return (pages[page_id] if pages is not None and page_id in pages
                else None)
    return next((page for one, _title, page in _surfaces(window)
                 if one == page_id), None)


def _parts(page) -> list:
    """*page* and the panels saved with it, each once."""
    found = [page]
    for panel in getattr(page, '_panels', None) or ():
        found += [part for part in _parts(panel) if part not in found]
    return found


def _named(parts, kind) -> dict:
    """``{name: part}`` of the *parts* that are of *kind*."""
    out: dict = {}
    for part in parts:
        if kind(part):
            name = type(part).__name__
            count = sum(key.split('.')[0] == name for key in out)
            out[f'{name}.{count}' if count else name] = part
    return out


def _is_list(part) -> bool:
    return isinstance(part, StoredListEdit)


def _is_options(part) -> bool:
    return hasattr(part, '_edited_from') and hasattr(part, 'set_option')


def _is_boxes(part) -> bool:
    return (not _is_options(part) and isinstance(
        getattr(part, '_pending', None), dict)
        and getattr(part, '_editors', None) is not None)


def _tables(page) -> list:
    return list(page.findChildren(ChildControlPanel))


# --------------------------------------------------------------------------- #
# Writing it down
# --------------------------------------------------------------------------- #

def _field_says(part, field_id, value) -> str:
    words = getattr(part, '_typedWords', None)
    words = words(field_id, value) if callable(words) else str(_plain(value))
    title = _title(getattr(part, '_client', None), field_id)
    return f'{title} = {words}' if words else title


def _list_entry(panel) -> dict:
    rows = panel._editRows()
    grid = getattr(panel, '_grid_field', None)
    return {'says': panel._editTitle(), 'rows': _plain(list(rows)),
            'origins': panel._editOrigins(rows),
            'shown': _plain(list(panel._edit_shown)),
            'base': _plain(list(panel._edit_base)), 'grid': _plain(grid)}


def _options_entries(name, panel) -> dict:
    from foammesh.view.gmsh_workflow.options_panel import _REMOVE
    return {option: {'says': f'{option} = {panel._words(value)}',
                     'panel': name, 'remove': value is _REMOVE,
                     'value': None if value is _REMOVE else _plain(value)}
            for option, value in panel._pending.items()}


def _row_name(values: dict) -> str:
    return str(values.get('name') or values.get('group_name') or '').strip()


def _forms_entries(tables) -> dict:
    out: dict = {}
    for panel in tables:
        for form in panel.typedForms():
            row = form.get('row')
            says = panel.tableName()
            name = _row_name(form['values'])
            out[f'{panel.collection_id}.{len(out)}'] = {
                'says': f'{says} ({name})' if name else says,
                'collection': str(panel.collection_id),
                'target': _plain(form['target']),
                'before': _plain(form['before']),
                'values': _plain(form['values']),
                'stored': _plain(row[1]) if row else None,
                'ticked': (None if form.get('ticked') is None
                           else _plain(form['ticked']))}
    return out


def _unfinished(page, parts, tables) -> dict:
    """What is typed where it cannot be typed in again."""
    out = {}
    line = QApplication.focusWidget()
    if (isinstance(line, QLineEdit) and line.isModified()
            and 'search' not in line.objectName().lower()):
        for panel in (part for part in parts if _is_list(part)):
            if panel.isAncestorOf(line):
                name = line.accessibleName() or panel._editTitle()
                out['line'] = {'says': f'{name} = {line.text()}'}
    for panel in tables:
        review = getattr(panel, 'reviewPending', None)
        if callable(review) and review():
            out['review'] = {'says': panel.tr('the spaces ticked in the '
                                              'review of detected regions')}
    return out


def capture(window) -> dict:
    """The typed values of every page, as ``typed_file`` keeps them."""
    pages: dict = {}
    seen: set = set()
    for page_id, title, page in _surfaces(window):
        try:
            tables = [panel for panel in _tables(page)
                      if id(panel) not in seen]
            seen.update(map(id, tables))
            parts = [] if page_id == GEOMETRY else _parts(page)
            held = {
                'fields': {str(field_id): {
                    'value': _plain(value),
                    'says': _field_says(part, field_id, value)}
                    for part in parts if _is_boxes(part)
                    for field_id, value in part._pending.items()},
                'lists': {name: _list_entry(panel) for name, panel
                          in _named(parts, _is_list).items()
                          if panel.is_dirty},
                'options': {option: entry for name, panel
                            in _named(parts, _is_options).items()
                            for option, entry
                            in _options_entries(name, panel).items()},
                'forms': _forms_entries(tables),
                'unfinished': _unfinished(page, parts, tables)}
        except Exception:                                    # noqa: BLE001
            logger.exception('the typed values of %s were not kept', page_id)
            continue
        held = {section: entries for section, entries in held.items()
                if entries}
        if held:
            pages[page_id] = {'title': title, **held}
    return pages


class TypedKeeper(QObject):
    """Hands what the pages hold to the open case's ``TypedFile``."""

    def __init__(self, window, autosave):
        super().__init__(window)
        self._window = window
        #: ``autosave()`` answers the open case's autosave, or None.
        self._autosave = autosave
        self._timer = QTimer(self)
        self._timer.setInterval(EVERY_MS)
        self._timer.timeout.connect(self.keep)
        self._timer.start()

    def keep(self) -> None:
        autosave = self._autosave()
        if autosave is None:
            return
        autosave.typed.source = self.keep
        try:
            pages = capture(self._window)
        except Exception:                                    # noqa: BLE001
            logger.exception('the typed values were not kept')
            return
        autosave.typed.keep(pages, autosave.applied_seq)

    def stop(self) -> None:
        self._timer.stop()
        autosave = self._autosave()
        if autosave is not None:
            autosave.typed.source = None
        self.deleteLater()


# --------------------------------------------------------------------------- #
# Typing it in again
# --------------------------------------------------------------------------- #

def _type(editor, field_id, value) -> None:
    editor.set_value(value)
    editor.valueChanged.emit(field_id, editor.value())


def _put_fields(page, held: dict, lost: list) -> None:
    boxes = [part for part in _parts(page) if _is_boxes(part)]
    typed = []
    for field_id, entry in held.items():
        part = next((part for part in boxes if field_id in part._editors),
                    None)
        if part is None:
            lost.append(entry)
            continue
        editor = part._editors[field_id]
        before = editor.value()
        if _same(before, entry['value']):
            continue                            # the case holds it by now
        typed.append((part, editor, field_id, before, entry))
        try:
            _type(editor, field_id, entry['value'])
        except Exception:                                    # noqa: BLE001
            logger.debug('%s was not taken', field_id, exc_info=True)
    for part, editor, field_id, before, entry in typed:
        if _same(editor.value(), entry['value']):
            continue
        try:                    # a box another one of them had to open first
            _type(editor, field_id, entry['value'])
            if _same(editor.value(), entry['value']):
                continue
        except Exception:                                    # noqa: BLE001
            logger.debug('%s was not taken', field_id, exc_info=True)
        lost.append(entry)
        editor.set_value(before)
        part._pending.pop(field_id, None)


def _put_list(panel, entry: dict, lost: list) -> None:
    rows, now = entry['rows'], _plain(list(panel._edit_base))
    live = list(panel._edit_live)
    if now != entry['base']:
        rows, clashes = merge_rows(rows, entry['origins'], entry['shown'],
                                   entry['base'], now, panel.rowKey)
        lost += [{'says': panel._clashWords(*clash)} for clash in clashes]
        live = []
    if rows == now and not entry.get('grid'):
        return
    if hasattr(panel, '_append'):               # the rows live in the table
        panel._fill(rows)
        panel._set_dirty(True)
    else:
        if len(live) != len(entry['shown']):
            live = []
        kept = []
        for row, origin in zip(rows, entry['origins']) if live else (
                (row, None) for row in rows):
            there = live[origin] if origin is not None else {}
            there.clear()
            there.update(row)
            kept.append(there)
        panel._rows = kept
        if entry.get('grid'):
            panel._grid_field = tuple(entry['grid'])
        panel._changed()
    if _plain(list(panel._editRows())) != rows:
        lost.append(entry)


def _put_options(panels: dict, held: dict, lost: list) -> None:
    from foammesh.view.gmsh_workflow.options_panel import _REMOVE
    touched = []
    for option, entry in held.items():
        panel = panels.get(entry.get('panel'))
        try:
            panel._stage(option, _REMOVE if entry.get('remove')
                         else entry['value'])
        except Exception:                                    # noqa: BLE001
            lost.append(entry)
            continue
        touched.append(panel)
    for panel in {id(panel): panel for panel in touched}.values():
        panel._fill()


def _put_form(tables, entry: dict, lost: list, reason: str) -> None:
    panel = next((panel for panel in tables
                  if str(panel.collection_id) == entry['collection']), None)
    if panel is None:
        lost.append(entry)
        return
    kind, key = entry['target']
    values, before = entry['values'], entry['before']
    rows = {row.get('__key__', index): row
            for index, row in enumerate(panel.rows())}
    if kind == 'add':
        # OK was pressed, and the row was stored just before the end.
        key = next((one for one, row in rows.items() if all(
            _same(row.get(name), value) for name, value in values.items()
            if name in row) and _row_name(values)), None)
        kind = 'add' if key is None else 'edit'
    else:
        key = next((one for one in rows if str(one) == str(key)), None)
        if key is None:
            lost.append(entry)                  # its row is there no more
            return
    ticked = entry.get('ticked')
    if kind == 'edit':
        row = rows[key]
        if ticked is None and all(_same(row.get(name), value)
                                  for name, value in values.items()
                                  if name in row):
            return
        stored = entry.get('stored')
        row = (key, row if stored is None or _plain(row) == stored else stored,
               before or values)
    else:
        row = None
    panel.refreshChoices()
    for name, value in values.items():
        editor = panel._editors.get(name)
        try:
            editor.set_value(value)
            taken = _same(editor.value(), value)
        except Exception:                                    # noqa: BLE001
            taken = False
        if not taken:
            lost.append({'says': f"{entry['says']}, " + _field_label(
                name, panel._descriptors.get(name)) + f' = {value}'})
    panel._load_selected()
    panel.putTypedForm({
        'target': (kind, key), 'before': before, 'values': values, 'row': row,
        'ticked': None if ticked is None else set(ticked)}, reason)


def put_back(window, pages: dict) -> tuple[list, list]:
    """Type *pages* in again: ``(titles that hold typed values, what could
    not be brought back)``."""
    titles, missing = [], []
    reason = window.tr('Typed before FoamMesh stopped, and not stored. Press '
                       'OK to store it, or Cancel.')
    for page_id, held in pages.items():
        title, lost = held.get('title') or page_id, []
        page = _page(window, page_id)
        if page is None:
            lost += [entry for section in held.values()
                     if isinstance(section, dict)
                     for entry in section.values()]
        else:
            parts = _parts(page)
            lists, options = _named(parts, _is_list), _named(
                parts, _is_options)
            jobs = [(held.get('fields') or {}, lambda held_: _put_fields(
                page, held_, lost))]
            for name, entry in (held.get('lists') or {}).items():
                panel = lists.get(name)
                if panel is None:
                    lost.append(entry)
                    continue
                jobs.append(({name: entry}, lambda held_, panel=panel: [
                    _put_list(panel, one, lost) for one in held_.values()]))
            jobs.append((held.get('options') or {},
                         lambda held_: _put_options(options, held_, lost)))
            tables = _tables(page)
            jobs += [({name: entry}, lambda held_: [
                _put_form(tables, one, lost, reason)
                for one in held_.values()])
                for name, entry in (held.get('forms') or {}).items()]
            for entries, job in jobs:
                try:
                    if entries:
                        job(entries)
                except Exception:                            # noqa: BLE001
                    logger.exception('typed values of %s did not come back',
                                     page_id)
                    lost += [entry for entry in entries.values()
                             if entry not in lost]
            lost += list((held.get('unfinished') or {}).values())
        if len(lost) < sum(len(section) for section in held.values()
                           if isinstance(section, dict)):
            titles.append(title)
        missing += [f"{title}: {entry.get('says') or ''}" for entry in lost]
    return list(dict.fromkeys(titles)), list(dict.fromkeys(missing))


__all__ = ['TypedKeeper', 'capture', 'put_back']
