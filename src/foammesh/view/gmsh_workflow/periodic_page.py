"""Gmsh workflow page: gmsh.periodic."""
from __future__ import annotations

from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from foammesh.view.widgets.empty_state import attach_empty_state

from .base import GmshTaskPage
from .periodic_arrow import (
    PeriodicArrowView, model_centre, scope_centre, scope_normal)
from .periodic_pair_panel import GmshPeriodicPairPanel


def periodic_step_needed(document) -> bool:
    """Plan 54 W3 (Q9). Does the model hold a periodic pair?

    The Periodic step is a row only then: a Gmsh periodic pair
    (``gmsh/periodicPairs``), a cyclic pair made on Geometry
    (``interfacePairs`` with coupling ``cyclic``) or a periodic surface
    relation. "Add periodic pair…" on Geometry makes the second, which
    brings the row back.
    """
    if not isinstance(document, dict):
        return True

    def rows(node):
        if isinstance(node, dict):
            return [row for row in node.values() if isinstance(row, dict)]
        if isinstance(node, (list, tuple)):
            return [row for row in node if isinstance(row, dict)]
        return []

    def text(value):
        return str(getattr(value, 'value', value) or '')

    if rows((document.get('gmsh') or {}).get('periodicPairs')):
        return True
    if any(text(row.get('coupling')) == 'cyclic'
           for row in rows(document.get('interfacePairs'))):
        return True
    return any(text(row.get('kind')) == 'periodic'
               for row in rows(document.get('surfaceRelations')))


def geometry_pairs(document) -> list:
    """DP-9336. The periodic pairs of the Geometry page: ``(key, row)``."""
    node = (document or {}).get('interfacePairs') or {}
    items = node.items() if isinstance(node, dict) else enumerate(node)
    return [(key, row) for key, row in items if isinstance(row, dict)
            and str(getattr(row.get('coupling'), 'value', row.get('coupling'))
                    or '') == 'cyclic']


def geometry_pair_names(document) -> list[str]:
    """The names of those the run uses (one switched off is not)."""
    return [str(row.get('name') or 'pair')
            for _key, row in geometry_pairs(document)
            if row.get('enabled', True)]


class GmshPeriodicPage(GmshTaskPage):
    """Periodic pairs, published as matched OpenFOAM cyclic patches."""

    task_id_default = 'gmsh.periodic'

    #: DP-560 (0924 rerun). MEASURED at the 420 px settings column: seven
    #: columns scrolled 282 px sideways. A pair is read as which surface maps
    #: onto which and how; the switch, the rotation angle and the match
    #: tolerance are in the editor the row opens.
    #: DP-6678. And in which form: conformal (cyclic) or non-conformal.
    COLUMNS = ('name', 'master_scope_token', 'slave_scope_token', 'transform',
               'form')

    #: DP-560. The transform maps the source surface onto the target, as the
    #: note below says; `Master geometry scope` named the store, not that.
    #: Plan 40 UXB1 (#34): source and target, not master and slave -- the
    #: stored keys keep their names, the screen says what each side does.
    HEADINGS = {'master_scope_token': 'Source surface',
                'slave_scope_token': 'Target surface'}

    #: W-O1. What the transform column means, and what a pair pointing the
    #: wrong way does. It explains one column of the table below, so it is
    #: said on the table and in the step help rather than above them.
    TRANSFORM_NOTE = (
        'The transform maps the source surface onto the target. A pair '
        'pointing the wrong way is rejected by Gmsh with "no corresponding '
        'point", so check the direction if a run fails there.')

    def geometryPairLines(self) -> list[str]:
        """One line per cyclic pair the Geometry page defines (UXD9, #32)."""
        # Plan 49 SR3. The sides are named from the pair's periodic relation
        # (the surface names, following a rename), not by patch uuid.
        try:
            document = self._client.configuration()
        except Exception:                                    # noqa: BLE001
            return []
        labels = {}
        for relation in (document.get('surfaceRelations') or {}).values():
            if isinstance(relation, dict):
                labels[str(relation.get('legacySource') or '')] = (
                    relation.get('ownerLabel'), relation.get('neighbourLabel'))
        lines = []
        for key, row in geometry_pairs(document):
            state = '' if row.get('enabled', True) else ' (off)'
            owner, neighbour = labels.get(f'interfacePairs/{key}',
                                          (None, None))
            lines.append('%s: %s to %s%s' % (
                row.get('name') or 'pair',
                owner or row.get('masterScopeToken') or '?',
                neighbour or row.get('slaveScopeToken') or '?', state))
        return lines

    def openGeometry(self) -> bool:
        """Stand on the Geometry step, where those pairs are edited."""
        from foammesh.app import app
        from foammesh.db.configurations_schema import Step

        navigation = getattr(getattr(app, 'window', None),
                             '_navigationView', None)
        opener = getattr(navigation, 'openStep', None)
        return bool(opener(Step.GEOMETRY)) if opener is not None else False

    def build_sections(self, layout) -> None:
        # Plan 40 UXD9 (#32). Cyclic pairs are defined once, on Geometry, and
        # reach the run from there; this page lists them and links back, and
        # keeps its own table for the Gmsh-only transforms.
        row = QWidget(self)
        row.setObjectName('gmshPeriodicGeometryPairs')
        box = QHBoxLayout(row)
        box.setContentsMargins(0, 0, 0, 0)
        self._geometryPairs = QLabel(row)
        self._geometryPairs.setObjectName('gmshPeriodicGeometryPairsList')
        self._geometryPairs.setWordWrap(True)
        box.addWidget(self._geometryPairs, 1)
        self._editOnGeometry = QPushButton(self.tr('Edit on geometry'), row)
        self._editOnGeometry.setObjectName('gmshPeriodicEditOnGeometry')
        self._editOnGeometry.setAccessibleDescription(self.tr(
            'Interface pairs are defined on the Geometry step.'))
        self._editOnGeometry.clicked.connect(self.openGeometry)
        box.addWidget(self._editOnGeometry, 0)
        layout.addWidget(row)
        self._showGeometryPairs()
        note = QLabel(self)
        note.setText(self.tr(self.TRANSFORM_NOTE))
        note.setObjectName('gmshPeriodicTransformNote')
        note.setWordWrap(True)
        note.setVisible(False)
        self._transformNote = note
        layout.addWidget(note)

        self.panel = GmshPeriodicPairPanel(
            self._client, 'gmsh.periodic_pairs.controls',
            self.tr('Periodic pairs'), columns=self.COLUMNS, parent=self,
            headings=self.HEADINGS, inline=True)
        self.panel.childrenChanged.connect(self.refresh_keeping_edits)
        self.panel.setToolTip(self.tr(self.TRANSFORM_NOTE))
        self.panel.setAccessibleDescription(self.tr(self.TRANSFORM_NOTE))
        layout.addWidget(self.panel)
        # Plan 44 MF20. No pairs is one line under the table's header.
        self.panelEmpty = attach_empty_state(
            self.panel.table, self.tr('No periodic pairs yet.'),
            'gmshPeriodicEmpty', cap_rows=8)
        self._showGeometryPairs()

        # Plan 41 GN11 (M-33). The source -> target arrow of the selected pair.
        self.arrow = PeriodicArrowView(self)
        layout.addWidget(self.arrow)
        self.panel.table.itemSelectionChanged.connect(self.refreshArrow)
        # The local API reaches the arrow through the case session.
        self._arrowApi = PeriodicArrowApi(self)
        self.registerArrowApi()

    def registerArrowApi(self) -> bool:
        """Tell the case session this page is in a window (idempotent)."""
        from foammesh.core.facade.plan48 import ag_gmsh_routes
        return ag_gmsh_routes.attach(
            self, ag_gmsh_routes.PERIODIC_ATTRIBUTE, self._arrowApi,
            self._client)

    def selectPair(self, row) -> bool:
        """Select a pair in the table (a click on its row): by name, key or
        row number. The arrow follows the selection."""
        rows = self.panel.rows()
        index = -1
        if isinstance(row, int) and not isinstance(row, bool):
            index = row if 0 <= row < len(rows) else -1
        else:
            for position, item in enumerate(rows):
                if str(row) in (str(item.get('name')),
                                str(item.get('__key__'))):
                    index = position
                    break
        if index < 0:
            return False
        self.panel.table.clearSelection()
        self.panel.table.selectRow(index)
        self.refreshArrow()
        return True

    def refreshArrow(self) -> None:
        row = None
        key = self.panel.selected_key()
        for item in self.panel.rows():
            if key is not None and item.get('__key__') == key:
                row = item
                break
        if row is None:
            self.arrow.showRow(None)
            return
        master = str(row.get('master_scope_token') or '')
        slave = str(row.get('slave_scope_token') or '')
        # DP-7131. The normals and the model's centre let the preview say
        # when the transform turns the source to face like the target.
        self.arrow.showRow(
            row, scope_centre(master), scope_centre(slave),
            scope_normal(master), scope_normal(slave), model_centre())

    def _showGeometryPairs(self) -> None:
        lines = self.geometryPairLines()
        self._geometryPairs.setText(
            self.tr('Pairs defined on geometry (used as they are):') + '\n'
            + '\n'.join(lines) if lines else
            self.tr('Pairs defined on Geometry: none. Cyclic pairs are '
                    'added there and used here as they are.'))
        empty = getattr(self, 'panelEmpty', None)
        if empty is not None:
            # DP-9336. "No periodic pairs yet" stood below the pair's name.
            try:
                names = geometry_pair_names(self._client.configuration())
            except Exception:                                # noqa: BLE001
                names = []
            empty.setText(
                self.tr('Set on Geometry: %s. No pair added here.')
                % ', '.join(names) if names
                else self.tr('No periodic pairs yet.'))

    def refresh(self) -> None:
        super().refresh()
        if hasattr(self, '_geometryPairs'):
            self._showGeometryPairs()
        self._moveProseBehindHelp()
        if hasattr(self, 'arrow'):
            self.refreshArrow()
        if hasattr(self, '_arrowApi'):
            self.registerArrowApi()

    def _moveProseBehindHelp(self) -> None:
        """The transform sentence, said through the help control DP-230 built."""
        described = self._description.text().strip()
        if self.TRANSFORM_NOTE not in described:
            described = (described + ' ' + self.TRANSFORM_NOTE).strip()
            self._description.setText(described)
        self._help.setDetail(described, self._prerequisites.text())


def _plain(value):
    """*value* as JSON: the arrow is a dataclass, tuples are lists."""
    if hasattr(value, 'to_dict'):
        return value.to_dict()
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


class PeriodicArrowApi:
    """The Periodic page's pair arrow, for the local API.

    ``core/facade/plan48/ag_gmsh_routes.py`` calls it; it runs on the GUI
    thread and refuses with ``ValueError(reason)``.
    """

    def __init__(self, page):
        self._page = page

    def arrow(self, row=None) -> dict:
        from foammesh.core.facade.plan48.ag_gmsh_routes import on_gui

        def run():
            page = self._page
            if row is not None and not page.selectPair(row):
                names = [str(item.get('name') or item.get('__key__'))
                         for item in page.panel.rows()]
                raise ValueError(
                    'there is no periodic pair %r; the pairs are: %s'
                    % (row, ', '.join(names) or 'none'))
            key = page.panel.selected_key()
            name = None
            for item in page.panel.rows():
                if key is not None and item.get('__key__') == key:
                    name = item.get('name')
                    break
            return {'row': name, 'key': key,
                    'info': _plain(page.arrow.info()),
                    'note': page.arrow.noteText()}
        return on_gui(run)
