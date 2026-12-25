"""Which boundaries a snappy layer group grows its layers on.

DP-524. A layer group that selects its patches by geometry (``patchSelector
geometry``, the schema default) is written into ``addLayersControls/layers``
only for the geometry rows that name it in ``geometry/*/layerGroup`` -- or, for
the far side of an interface, ``slaveLayerGroup``: that binding is all
``CaseBuilder._layer_surfaces`` reads. The legacy Boundary Layers page set it
through the "Select boundaries" list of its (since removed) group dialog. The routed
Layers page edits groups in the shared child editor, which had no such list,
so a group added there on the default selector grew layers on nothing -- the
same gap DP-490 closed for the castellation refinement groups.

This is that list again, over the same store and the legacy dialog's rules:
boundary and interface rows, not the bounding Hex6's faces, not a row another
group holds, a merged boundary once under its merged name, and the slave side
of an interface as its own ``<name>_slave`` entry. It is shown in the row
editor under ``Selects patches by`` while that says ``geometry``; a group that
matches by pattern reads no binding, so saving one releases what it held.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QLabel, QListWidget, QListWidgetItem, QVBoxLayout, QWidget,
)

from foammesh.db.configurations_schema import CFDType
from foammesh.view.geometry.display_name import readable_geometry_name
from foammesh.view.geometry.merged_boundaries import MergedBoundaries
from foammesh.view.snappy_workflow.membership_pick import ViewportPick

from .refinement_membership import (
    Choice, _PLATES, _GeometryView, _bind, _key, _order, _taken,
    geometry_rows,
)

#: The selector value under which the geometry binding is what is read.
BY_GEOMETRY = 'geometry'
BY_PATTERN = 'pattern'

#: The two stored fields, and the facade spelling each is patched under.
MASTER = ('layerGroup', 'layer_group')
SLAVE = ('slaveLayerGroup', 'slave_layer_group')

_LAYERED = (CFDType.BOUNDARY.value, CFDType.INTERFACE.value)

#: The roles whose two sides share their points.
_NO_LAYERS = ('blockingBaffle', 'regionInterfaceConformal', 'internalFace',
              'jumpSurface')


#: Plan 37 UF20. Layer groups written a moment ago whose geometry binding is
#: still on its way. A group is created (or edited) first and bound second, as
#: two writes; between them no geometry row names it, which is exactly how an
#: unused group looks to the legacy Boundary layer page's prune. MEASURED
#: live (snappy elbow): ``create meshing.layers.groups/1`` at 15:48:03.7, the
#: hidden legacy page's ``remove unused layer groups`` at 15:48:04.5, the
#: binding at 15:48:10.1 -- the user's group was gone and the page's default
#: "Walls" took its id.
_BINDING_PENDING: set[str] = set()


def hold_binding(group) -> None:
    """Mark *group* as written and about to be bound."""
    key = _key(group)
    if key is not None:
        _BINDING_PENDING.add(key)


def release_binding(group) -> None:
    """The binding for *group* has landed (or will not come)."""
    key = _key(group)
    if key is not None:
        _BINDING_PENDING.discard(key)


#: Group writes sent and not yet answered. MEASURED on the re-run: the case
#: announces the create before the page hears its answer, and the legacy page
#: repaints -- and prunes -- on that announcement, so while a write is out no
#: id is known yet and every unbound group has to be spared.
_WRITES_OUT = [0]


def begin_group_write() -> None:
    """A group create or edit has been sent; its id is not known yet."""
    _WRITES_OUT[0] += 1


def end_group_write() -> None:
    """The write sent by ``begin_group_write`` has been answered."""
    _WRITES_OUT[0] = max(0, _WRITES_OUT[0] - 1)


def binding_pending(group) -> bool:
    """Whether *group* is between its write and its binding."""
    if _WRITES_OUT[0]:
        return True
    key = _key(group)
    return key is not None and key in _BINDING_PENDING


def _entry(gId, slave: bool) -> str:
    return f'{gId}s' if slave else str(gId)


def split_entry(entry: str):
    """``(gId, slave)`` for one list entry."""
    entry = str(entry)
    if entry.endswith('s'):
        return entry[:-1], True
    return entry, False


def bound_layer_groups(configuration) -> set:
    """The layer group ids at least one geometry row is bound to."""
    groups = set()
    for row in geometry_rows(configuration).values():
        for stored, _field in (MASTER, SLAVE):
            group = _key(row.get(stored))
            if group is not None:
                groups.add(group)
    return groups


def bound_layer_names(configuration) -> dict:
    """DP-8544. ``{group: [names of the walls bound to it]}``, by the names
    and in the order of the list they are ticked in."""
    rows = geometry_rows(configuration)
    merged = MergedBoundaries(_GeometryView(rows))
    found: dict = {}
    for gId, row in sorted(rows.items(), key=_order):
        for (stored, _field), side in ((MASTER, ''), (SLAVE, '_slave')):
            group = _key(row.get(stored))
            if group is not None and not merged.isFollower(gId):
                found.setdefault(group, []).append(
                    _shown_name(rows, merged, gId) + side)
    return found


def _shown_name(rows, merged, gId) -> str:
    row = rows[gId]
    parent = rows.get(_key(row.get('volume')) or '', {}).get('name')
    return merged.nameFor(gId, readable_geometry_name(
        row.get('name'), path=row.get('path'), parent=parent))


class LayerMembership(QWidget):
    """A checkable list of the boundaries one layer group grows layers on.

    ``load(group)`` fills it for the row about to be edited -- ``None`` for a
    row not created yet -- and ``commit(group)`` writes the difference through
    ``geometry.items.patch`` once the group has its id. *selector* returns the
    row's ``patch_selector`` as the editor holds it.
    """

    def __init__(self, client, selector=None, parent=None, service=None):
        super().__init__(parent)
        self._client = client
        self._selector = selector
        self._loadedFor = None
        self._loaded = False
        self._loads = 0
        self._initial: set = set()
        self._told: dict = {}
        self._merged = MergedBoundaries(_GeometryView({}), rows=())

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        # The contents, not this widget, follow the selector: the dialog's
        # relevance rule shows this row whenever it shows the selector, and
        # showing a widget does not re-show a child hidden on purpose.
        self._body = QWidget(self)
        body = QVBoxLayout(self._body)
        body.setContentsMargins(0, 0, 0, 0)
        title = self.tr('Select boundaries')
        self._title = QLabel(title)
        body.addWidget(self._title)
        self.list = QListWidget()
        self.list.setObjectName('layerGroupMembership')
        self.list.setAccessibleName(title)
        self.list.setToolTip(self.tr(
            'The boundaries this group grows layers on. A group that covers '
            'no boundary is not written to the mesher.'))
        body.addWidget(self.list)
        # Plan 43 LY13 D1 (C-154). The legacy dialog ticked boundaries by
        # clicking them in the viewport; so does this list. A pick ticks the
        # boundary's own side, never its `_slave` side.
        self.pick = ViewportPick(
            self.list, self._rowsPicked, self._pickable, service=service,
            parent=self, name=self.tr('Pick in view'))
        self.pick.toggle.setObjectName('layerGroupPickInView')
        body.addWidget(self.pick.toggle)
        self._empty = QLabel(self.tr(
            'There is no boundary to grow layers on yet.'))
        self._empty.setWordWrap(True)
        body.addWidget(self._empty)
        layout.addWidget(self._body)

    # -- following the selector -------------------------------------------- #

    def selector(self) -> str:
        if self._selector is None:
            return BY_GEOMETRY
        try:
            value = self._selector()
        except Exception:                                    # noqa: BLE001
            return BY_GEOMETRY
        value = getattr(value, 'value', value)
        return str(value or BY_GEOMETRY)

    def byGeometry(self) -> bool:
        return self.selector() != BY_PATTERN

    def syncSelector(self, *_args) -> None:
        self._body.setVisible(self.byGeometry())

    def showEvent(self, event):
        # The editors are loaded with their signals blocked, so the value the
        # dialog opens on is read here rather than waited for.
        self.syncSelector()
        super().showEvent(event)

    # -- reading ----------------------------------------------------------- #

    def _configuration(self) -> dict:
        try:
            return self._client.configuration() or {}
        except Exception:                                    # noqa: BLE001
            return {}

    def _eligible(self, configuration, group):
        """``(entry, label, checked)`` for every boundary this group may take."""
        rows = geometry_rows(configuration)
        hex6 = _key(((configuration or {}).get('baseGrid') or {})
                    .get('boundingHex6'))
        entries = []
        for gId, row in sorted(rows.items(), key=_order):
            cfd = row.get('cfdType')
            if cfd not in _LAYERED:
                continue
            if hex6 is not None and (
                    gId == hex6
                    or (row.get('shape') in _PLATES
                        and _key(row.get('volume')) == hex6)):
                continue
            if self._merged.isFollower(gId):
                continue
            label = _shown_name(rows, self._merged, gId)
            sides = [(False, MASTER)]
            if cfd == CFDType.INTERFACE.value:
                sides.append((True, SLAVE))
            for slave, (stored, _field) in sides:
                owner = _key(row.get(stored))
                if owner is not None and owner != group:
                    continue
                # DP-7571, DP-7802. snappyHexMesh adds no layers on either
                # side of a baffle or of a wall between two regions, so only
                # one this group already holds is listed, to be unticked.
                if (owner is None
                        and row.get('surfaceRole') in _NO_LAYERS):
                    continue
                entries.append((_entry(gId, slave),
                                f'{label}_slave' if slave else label,
                                group is not None and owner == group))
        return entries

    def load(self, group=None) -> None:
        """Show the boundaries open to *group*, checking the ones it holds."""
        group = _key(group)
        configuration = self._configuration()
        self._merged = MergedBoundaries(
            _GeometryView(geometry_rows(configuration)))
        self.list.clear()
        self._initial = set()
        self._told = {}
        for entry, label, checked in self._eligible(configuration, group):
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, entry)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if checked
                               else Qt.CheckState.Unchecked)
            self.list.addItem(item)
            if checked:
                self._initial.add(entry)
        self._empty.setVisible(self.list.count() == 0)
        self.list.setVisible(self.list.count() > 0)
        self.pick.setVisible(self.list.count() > 0)
        self.pick.refresh()
        self._loadedFor = group
        self._loaded = True
        self._loads += 1
        self.syncSelector()

    def _listed(self) -> list:
        return [str(self.list.item(index).data(Qt.ItemDataRole.UserRole))
                for index in range(self.list.count())]

    def _pickable(self) -> set:
        out = set()
        for entry in self._listed():
            gId, slave = split_entry(entry)
            if not slave:
                out.update(self._merged.cover(gId))
        return out

    def _rowsPicked(self, stable_id) -> list:
        stable_id = str(stable_id)
        rows = []
        for entry in self._listed():
            gId, slave = split_entry(entry)
            if not slave and stable_id in self._merged.cover(gId):
                rows.append(entry)
        return rows

    def hideEvent(self, event):
        self.pick.detach()
        self.pick.toggle.setChecked(False)
        super().hideEvent(event)

    def checked(self) -> set:
        return {str(self.list.item(index).data(Qt.ItemDataRole.UserRole))
                for index in range(self.list.count())
                if self.list.item(index).checkState() == Qt.CheckState.Checked}

    def setChecked(self, entries) -> None:
        wanted = {str(entry) for entry in entries}
        for index in range(self.list.count()):
            item = self.list.item(index)
            item.setCheckState(
                Qt.CheckState.Checked
                if str(item.data(Qt.ItemDataRole.UserRole)) in wanted
                else Qt.CheckState.Unchecked)

    # -- writing ----------------------------------------------------------- #

    def choice(self, selector=None) -> Choice:
        """What the list says now, for a :meth:`commit` that comes later.

        *selector* is the ``patch_selector`` the row is stored with.
        """
        by = str(getattr(selector, 'value', selector) or self.selector())
        return Choice.of(self, self.checked() if by != BY_PATTERN else ())

    def pending(self, group, choice: Choice | None = None) -> dict:
        """``{facade field: {gId: group or None}}`` still to be written.

        Empty unless the list was loaded for this row. A group that matches
        by pattern reads no binding, so it keeps none: whatever it held is
        released, and those boundaries are offered to other groups again.
        """
        group = _key(group)
        choice = choice or self.choice()
        if not choice.isFor(group):
            return {}
        decided = {entry: group for entry in choice.checked - choice.initial}
        decided.update(
            {entry: None for entry in choice.initial - choice.checked})
        changes = {MASTER[1]: {}, SLAVE[1]: {}}
        owners = self._owners()
        for entry, value in decided.items():
            if value is None and owners.get(entry) not in (None, group):
                continue                    # another group has it by now
            gId, slave = split_entry(entry)
            field = SLAVE[1] if slave else MASTER[1]
            # R137. A merged boundary stands for every row it covers; each of
            # them carries the group, or layers reach one side of the wall.
            changes[field].update(choice.merged.expand({gId: value}))
        return {field: rows for field, rows in changes.items() if rows}

    def _owners(self) -> dict:
        """DP-7776. ``{entry: the group that side is bound to now}``."""
        return {_entry(gId, slave): _key(row.get(stored))
                for gId, row in geometry_rows(self._configuration()).items()
                for slave, (stored, _field) in ((False, MASTER),
                                                (True, SLAVE))}

    def takenElsewhere(self) -> list:
        """DP-7776. The boundaries ticked here that another group took."""
        return (_taken(self, self.checked() - self._initial)
                if self.byGeometry() else [])

    def commit(self, group, then=None, refused=None, choice=None) -> None:
        """Bind the checked boundaries to *group*, release the unchecked.

        *choice* is what was ticked when OK was pressed (DP-7994).

        DP-1190. *refused(result)* hears of the first binding write the
        facade refused (a locked step refuses them all), before *then*.
        """
        choice = choice or self.choice()
        changes = self.pending(group, choice)
        choice.finish(self)
        _write(self._client, changes, then, refused=refused)


def _write(client, changes: dict, then=None, refused=None) -> None:
    """Write each field's ``{gId: group}`` together, then call *then*.

    DP-8265. Both sides of every surface are one command.
    """
    rows: dict = {}
    for field, bound in sorted(changes.items()):
        for gId, group in bound.items():
            rows.setdefault(gId, {})[field] = group
    _bind(client, rows, then, refused)


def unbind_layer_group(client, group, then=None, refused=None) -> None:
    """Clear every row bound to a layer group that was just removed.

    Row ids are reused, so a binding left behind on a removed group is
    inherited by the next group created under the same id.
    """
    group = _key(group)
    try:
        configuration = client.configuration() or {}
    except Exception:                                        # noqa: BLE001
        configuration = {}
    changes = {}
    for stored, field in (MASTER, SLAVE):
        rows = {gId: None for gId, row in geometry_rows(configuration).items()
                if _key(row.get(stored)) == group}
        if rows:
            changes[field] = rows
    _write(client, changes, then, refused=refused)
