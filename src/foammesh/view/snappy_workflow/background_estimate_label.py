"""The background cell and RAM estimate, as a label a page can carry.

Plan 37 #7. The guided base-grid and castellation pages and the legacy
castellation page say the same thing, from the same source:
``core.mesh.background_estimate`` over the case as it is being edited and the
surfaces' extent from the viewport -- the extent a run hands the case builder.
"""
from __future__ import annotations

from PySide6.QtWidgets import QLabel

from foammesh.core.mesh import background_estimate


def geometry_bounds():
    """The surfaces' extent in the viewport as six numbers, or ``None``."""
    try:
        from foammesh.app import app

        window = app.window
        manager = getattr(window, 'geometryManager', None) if window else None
        surfaces = getattr(manager, 'getSurfaceBounds', None)
        extent = surfaces() if surfaces is not None else None
        return extent.toTuple() if extent is not None else None
    except Exception:                                       # noqa: BLE001
        return None


def _storable(value):
    value = getattr(value, 'value', value)
    if isinstance(value, bool) or value is None:
        return value
    return str(value)


def overlay(db, pending) -> None:
    """Write the page's unsaved edits into the detached copy ``db``, so the
    estimate follows what is typed before Update."""
    if not pending:
        return
    from foammesh.core.facade import FIELD_REGISTRY

    for field_id, value in dict(pending).items():
        try:
            path = FIELD_REGISTRY.get(field_id).storage_path
        except Exception:                                   # noqa: BLE001
            continue
        if not path:
            continue
        try:
            # DP-8354. One emptied counts too: back to Auto, no Hex6. A field
            # that has to hold a value refuses it and keeps the one it has.
            db.setValue(path, None if value == '' else _storable(value))
        except Exception:                                   # noqa: BLE001
            continue


MAX_GLOBAL_PATH = 'castellation/maxGlobalCells'


def max_global_cells(db) -> int | None:
    """The case's ``maxGlobalCells`` (DP-2401), or ``None``.

    ``None`` too for the stored default, which means "from memory" (Plan 50
    IP3): the limit a run gets is then what the free RAM holds, not a number
    to compare the background against."""
    from foammesh.support.resource_budget import SAFE_MAX_CELLS

    try:
        value = int(float(db.getValue(MAX_GLOBAL_PATH)))
    except Exception:                                       # noqa: BLE001
        return None
    return None if value == SAFE_MAX_CELLS else value


def current(client=None, pending=None, db=None, want_budget=False):
    """The estimate for the open case with ``pending`` edits laid over it.

    With *want_budget* the answer is ``(estimate, maxGlobalCells)``.
    """
    if db is None:
        try:
            if client is None:
                from foammesh.app import app

                client = app.facadeClient
            db = client.checkout()
        except Exception:                                   # noqa: BLE001
            return None
        overlay(db, pending)
    found = background_estimate.estimate(db, geometry_bounds())
    if found is not None and want_budget:
        found = (found, max_global_cells(db))
    return found


def grid_shape(client, pending=None, db=None):
    """Plan 58 GL. The base grid as the writer would write it now, with the
    page's edits: ``(shape, reason)``, one of them empty.

    *db* is a working copy the caller keeps while a side is pulled, so that
    not every step of the mouse copies the whole case.
    """
    from foammesh.core.mesh import grid_lines

    bounds = geometry_bounds()
    if db is None:
        try:
            db = client.checkout()
        except Exception:                                   # noqa: BLE001
            return None, ''
    overlay(db, pending)
    try:
        shape = grid_lines.shape_for(db, bounds)
    except Exception:                                       # noqa: BLE001
        # A value the writer refuses; the page says which, where it is typed.
        return None, ''
    if shape is None:
        return None, 'Blocks written by hand are not drawn.'
    return shape, ''


def prepare(label: QLabel, object_name: str) -> QLabel:
    """Name and wrap a page's estimate label; it stays hidden until there is
    an estimate to show."""
    label.setVisible(False)
    label.setObjectName(object_name)
    label.setWordWrap(True)
    label.setAccessibleName('Background cell and memory estimate')
    # 2026-12-15 GUI audit: it sits between two cards and was flush with
    # the sheet's edge; its text now starts where a card's text starts
    # (the card's 1 px border and 8 px padding).
    from foammesh.view.theming.metrics import SPACE_SM
    label.setContentsMargins(SPACE_SM + 1, 0, SPACE_SM + 1, 0)
    label.setProperty('foammeshTone', 'secondary')
    return label


def folded_summary(text: str) -> str:
    """The one line a folded estimate shows: each warning, its first sentence.

    DP-6483. The whole warning line was the summary, and the budget line
    opens with its numbers ("maxGlobalCells is 30,000 and the background
    alone is about 70,640 cells. Warning: ..."), so at the settings column's
    width the fold cut it before the warning. The line now starts at the
    word Warning; the whole text is still one click (or the tooltip) away.
    """
    import re

    found = []
    for line in str(text or '').splitlines():
        at = line.find('Warning')
        if at < 0:
            continue
        rest = line[at:]
        end = re.search(r'\.(\s|$)', rest)
        found.append(rest[:end.start() + 1] if end else rest)
    return ' '.join(found)


def _zone_fault(client=None, pending=None, db=None) -> str:
    """DP-9350. Why the fine zone as typed cannot be laid out, or ''."""
    from foammesh.core.mesh import fine_zone

    try:
        if db is None:
            if client is None:
                from foammesh.app import app

                client = app.facadeClient
            db = client.checkout()
            overlay(db, pending)
        fine_zone.read(
            lambda name: db.getValue(f'baseGrid/fineZone/{name}'),
            geometry_bounds())
    except ValueError as error:
        said = str(error)
        return said[:1].upper() + said[1:] + '.'
    except Exception:                                       # noqa: BLE001
        return ''
    return ''


def show(label, client=None, pending=None, db=None, *, budget=False):
    """Fill ``label`` and return the estimate it shows.

    *budget* is the castellation page's: it adds the advisory about how much
    of ``maxGlobalCells`` the starting cells take (DP-2401).
    """
    if label is None:
        return None
    found = current(client, pending, db, want_budget=budget)
    maximum = None
    if budget and found is not None:
        found, maximum = found
    # Plan 33 check 1: the settings column holds no standing prose. With no
    # case or no geometry there is nothing to count, so nothing is said;
    # once there is, the count is what the sizing above it costs.
    text = background_estimate.describe(
        found, max_global_cells=maximum) if found else ''
    wrong = '' if found is not None else _zone_fault(client, pending, db)
    text = wrong or text                                    # DP-9350
    label.setText(text)
    summary = getattr(label, 'setSummary', None)
    if callable(summary):
        # Plan 44 FX2. A folded estimate (Castellation) keeps any warning on
        # its one line; with none it is the estimate itself on one line.
        summary(folded_summary(text))
    label.setVisible(found is not None or bool(wrong))
    label.setProperty('warning', bool(
        wrong or (found is not None and found.over_ram)))
    return found
