"""Which geometry rows a castellation refinement group refines.

DP-490 (audit MA-04). A surface refinement group is a ``refinementSurfaces``
entry only once some surface row names it in ``geometry/*/castellationGroup``,
and a volume refinement group a ``refinementRegions`` entry only once a volume
row does: that binding is the one thing the writer reads
(``CaseBuilder._refinement_surfaces`` / ``_refinement_regions``). The legacy
Castellation page set it through the "Select surfaces" / "Select volumes"
lists of ``SurfaceRefinementDialog`` and ``VolumeRefinementDialog``. Routing
the task through the shared child editor (759bc490) kept the levels and lost
the lists, so every group saved from the current route was bound to nothing:
MEASURED on the audit's S1 and S2 cases, the saved rows asked for levels 1/2
and inside-2, every ``castellationGroup`` was null, and the dictionary written
next carried ``level (0 0)`` and an empty ``refinementRegions``.

This is those lists again, over the same store, the same eligibility rules
and the same merged-boundary expansion -- shown inside the row editor, under
the group's name, where the decision is made.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QLabel, QListWidget, QListWidgetItem, QVBoxLayout, QWidget,
)

from foammesh.core.facade.commands import RowFields
from foammesh.db.configurations_schema import GeometryType, Shape
from foammesh.view.facade_client import submit
from foammesh.view.geometry.display_name import readable_geometry_name
from foammesh.view.geometry.merged_boundaries import MergedBoundaries
from foammesh.view.snappy_workflow.membership_pick import ViewportPick

SURFACE = GeometryType.SURFACE.value
VOLUME = GeometryType.VOLUME.value

#: The six faces a bounding Hex6 publishes as surface rows.
_PLATES = tuple(Shape.PLATES.value)
#: DP-578. The surface rows a surface refinement group can refine; DP-668
#: adds the closed surface of a box, sphere or cylinder.
_SURFACE_GROUP_SHAPES = (Shape.TRI_SURFACE_MESH.value, '', None,
                         Shape.HEX.value, Shape.SPHERE.value,
                         Shape.CYLINDER.value)


class _Row:
    def __init__(self, values: dict):
        self._values = values

    def value(self, name):
        return self._values.get(name)


class _GeometryView:
    """The one ``db`` call :class:`MergedBoundaries` makes, over a dict."""

    def __init__(self, geometry: dict):
        self._geometry = geometry

    def getElements(self, _path):
        return {key: _Row(value) for key, value in self._geometry.items()}


def _key(value):
    """A stored group id, or None; ids are compared as strings."""
    if value is None:
        return None
    text = str(value).strip()
    return None if text in ('', 'None') else text


def _order(item):
    key = item[0]
    return (not key.isdigit(), int(key) if key.isdigit() else 0, key)


def geometry_rows(configuration) -> dict:
    """``{gId: stored fields}`` of the configuration's geometry rows."""
    geometry = (configuration or {}).get('geometry') or {}
    return {str(key): dict(value) for key, value in geometry.items()
            if isinstance(value, Mapping)}      # DP-8544: a view's rows too


def bound_groups(configuration, kind: str) -> set:
    """The group ids at least one *kind* row is bound to."""
    return {_key(row.get('castellationGroup'))
            for row in geometry_rows(configuration).values()
            if row.get('gType') == kind
            and _key(row.get('castellationGroup')) is not None}


class RefinementMembership(QWidget):
    """A checkable list of the geometry rows one refinement group refines.

    ``load(group)`` fills it for the row about to be edited -- ``None`` for a
    row not created yet -- and ``commit(group)`` writes the difference
    through ``geometry.items.patch`` once the group has its id.
    """

    #: Plan 43 LY13 D1. The ticked rows changed, so the rows of the editor
    #: this list sits in that depend on them (`unreadKeys`) must be re-judged.
    unreadChanged = Signal()

    def __init__(self, client, kind: str, parent=None, service=None):
        super().__init__(parent)
        self._client = client
        self._kind = kind
        self._loadedFor = None
        self._loaded = False
        self._loads = 0
        self._initial: set = set()
        self._told: dict = {}
        self._merged = MergedBoundaries(_GeometryView({}), rows=())

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        title = (self.tr('Select surfaces') if kind == SURFACE
                 else self.tr('Select volumes'))
        self._title = QLabel(title)
        layout.addWidget(self._title)
        self.list = QListWidget()
        self.list.setObjectName(f'castellation{kind.title()}Membership')
        self.list.setAccessibleName(title)
        self.list.setToolTip(
            self.tr('The surfaces this group refines. A group that refines '
                    'no surface is not written to the mesher.')
            if kind == SURFACE else
            self.tr('The volumes this group refines. A group that refines '
                    'no volume is not written to the mesher.'))
        layout.addWidget(self.list)
        # Plan 43 LY13 D1 (C-074, C-089). The legacy dialogs ticked rows by
        # clicking the surface in the viewport; so does this list.
        self.pick = ViewportPick(
            self.list, self._rowsPicked, self._pickable, service=service,
            parent=self, name=self.tr('Pick in view'))
        self.pick.toggle.setObjectName(f'castellation{kind.title()}PickInView')
        layout.addWidget(self.pick.toggle)
        self._empty = QLabel(self._emptyText())
        self._empty.setWordWrap(True)
        layout.addWidget(self._empty)
        self.list.itemChanged.connect(lambda *_: self.unreadChanged.emit())

    # -- reading ----------------------------------------------------------- #

    def _configuration(self) -> dict:
        try:
            return self._client.configuration() or {}
        except Exception:                                    # noqa: BLE001
            return {}

    def _emptyText(self, holders=()) -> str:
        """Why the list is empty. *holders*: the groups that hold what a new
        group could have refined (DP-8089)."""
        if holders:
            names = ', '.join(f'"{name}"' for name in holders)
            if self._kind == SURFACE:
                text = (self.tr('Every surface is already in the group {0}. '
                                'Take it out there first.')
                        if len(holders) == 1 else
                        self.tr('Every surface is already in one of the '
                                'groups {0}. Take it out there first.'))
            else:
                text = (self.tr('Every volume is already in the group {0}. '
                                'Take it out there first.')
                        if len(holders) == 1 else
                        self.tr('Every volume is already in one of the '
                                'groups {0}. Take it out there first.'))
            return text.format(names)
        if self._kind == SURFACE:
            return self.tr('There is no surface to refine yet.')
        return self.tr('There is no volume to refine yet. Add one on the '
                       'Geometry page.')

    def _holders(self, configuration) -> list:
        """The names of the groups that hold rows of this kind."""
        rows = geometry_rows(configuration)
        groups = ((configuration or {}).get('castellation') or {}).get(
            'refinementSurfaces' if self._kind == SURFACE
            else 'refinementVolumes') or {}
        named = {str(key): str((value or {}).get('groupName') or key)
                 for key, value in groups.items()}
        held = {_key(row.get('castellationGroup')) for row in rows.values()
                if row.get('gType') == self._kind}
        return sorted(named[key] for key in held - {None} if key in named)

    def _eligible(self, configuration, group):
        """``(gId, label, checked)`` for every row this group may refine.

        The legacy dialogs' rules: rows of this kind, not the bounding Hex6
        or its faces, not bound to another group, and a merged boundary once
        under its merged name rather than once per row it folded.
        """
        rows = geometry_rows(configuration)
        hex6 = _key(((configuration or {}).get('baseGrid') or {})
                    .get('boundingHex6'))
        entries = []
        for gId, row in sorted(rows.items(), key=_order):
            if row.get('gType') != self._kind:
                continue
            if hex6 is not None:
                if self._kind == VOLUME and gId == hex6:
                    continue
                if (self._kind == SURFACE and row.get('shape') in _PLATES
                        and _key(row.get('volume')) == hex6):
                    continue
            if self._kind == SURFACE and self._merged.isFollower(gId):
                continue
            owner = _key(row.get('castellationGroup'))
            if owner is not None and owner != group:
                continue
            # DP-578. A surface group refines imported surfaces and (DP-668)
            # a box, sphere or cylinder surface; any other modelled surface
            # has no writer and a group bound
            # to it wrote nothing. Still listed when already bound, so an old
            # project can take it off.
            if (self._kind == SURFACE
                    and row.get('shape') not in _SURFACE_GROUP_SHAPES
                    and (group is None or owner != group)):
                continue
            parent = rows.get(_key(row.get('volume')) or '', {}).get('name')
            label = readable_geometry_name(
                row.get('name'), path=row.get('path'), parent=parent)
            label = self._merged.nameFor(gId, label)
            entries.append((gId, label, group is not None and owner == group))
        return entries

    def _heldElsewhere(self, configuration, group) -> str:
        """DP-9042. The rows left off the list because another group has
        them, each with that group's name, or ''."""
        rows = geometry_rows(configuration)
        groups = ((configuration or {}).get('castellation') or {}).get(
            'refinementSurfaces' if self._kind == SURFACE
            else 'refinementVolumes') or {}
        named = {_key(key): str((value or {}).get('groupName') or key)
                 for key, value in groups.items()}
        found = []
        for gId, row in sorted(rows.items(), key=_order):
            owner = _key(row.get('castellationGroup'))
            if (row.get('gType') != self._kind or owner not in named
                    or owner == group
                    or (self._kind == SURFACE
                        and self._merged.isFollower(gId))):
                continue
            label = readable_geometry_name(
                row.get('name'), path=row.get('path'),
                parent=rows.get(_key(row.get('volume')) or '', {}).get('name'))
            found.append(self.tr('{0} (in "{1}")').format(
                self._merged.nameFor(gId, label), named[owner]))
        if not found:
            return ''
        return self.tr('In other groups: {0}.').format(', '.join(found))

    def load(self, group=None) -> None:
        """Show the rows open to *group*, checking the ones bound to it."""
        group = _key(group)
        configuration = self._configuration()
        if self._kind == SURFACE:
            self._merged = MergedBoundaries(
                _GeometryView(geometry_rows(configuration)))
        self.list.clear()
        self._initial = set()
        self._told = {}
        for gId, label, checked in self._eligible(configuration, group):
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, gId)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if checked
                               else Qt.CheckState.Unchecked)
            self.list.addItem(item)
            if checked:
                self._initial.add(gId)
        empty = self.list.count() == 0
        held = '' if empty else self._heldElsewhere(configuration, group)
        if empty:
            self._empty.setText(
                self._emptyText(self._holders(configuration)))
        else:
            self._empty.setText(held)
        self._empty.setVisible(empty or bool(held))
        self.list.setVisible(self.list.count() > 0)
        self.pick.setVisible(self.list.count() > 0)
        self.pick.refresh()
        self._loadedFor = group
        self._loaded = True
        self._loads += 1

    def _effectiveCfdType(self, rows: dict, gId) -> str:
        """What a surface is for, as `CaseBuilder` decides it (DP-387).

        The cell-zone choice sits on the *volume*; the surfaces that bound
        it stay ``boundary`` in their own row, or are internal faces
        (``none``, DP-8034), and are read as ``cellZone``.
        """
        row = rows.get(str(gId)) or {}
        cfd = str(row.get('cfdType') or 'boundary')
        if cfd not in ('boundary', 'none'):
            return cfd
        owner = rows.get(_key(row.get('volume')) or '')
        if owner and str(owner.get('cfdType') or 'none') == 'cellZone':
            return 'cellZone'
        return cfd

    def unreadKeys(self) -> frozenset:
        """Row-editor fields the ticked surfaces do not read.

        Plan 43 LY13 D1, as the legacy surface dialog's
        ``_showTheRowsThatAreRead``: ``patchGroups`` lands in ``patchInfo``,
        which only a surface that makes a patch has; the zone side and its
        seed are read only on a surface that writes a cell zone. A volume
        group reads every field, so it hides none.
        """
        if self._kind != SURFACE:
            return frozenset()
        rows = geometry_rows(self._configuration())
        ticked = {gId: None for gId in self.checked()}
        covered = self._merged.expand(ticked) if ticked else {}
        kinds = {self._effectiveCfdType(rows, gId) for gId in covered}
        hidden = set()
        if not (kinds - {'none', 'cellZone'}):
            hidden.add('patch_groups')
        if 'cellZone' not in kinds:
            hidden |= {'zone_mode', 'zone_inside_point.x',
                       'zone_inside_point.y', 'zone_inside_point.z'}
        return frozenset(hidden)

    def _listed(self) -> list:
        return [str(self.list.item(index).data(Qt.ItemDataRole.UserRole))
                for index in range(self.list.count())]

    def _pickable(self) -> set:
        """Every stable id a viewport pick may tick: a row, or what it folds."""
        out = set()
        for key in self._listed():
            out.update(self._merged.cover(key))
        return out

    def _rowsPicked(self, stable_id) -> list:
        stable_id = str(stable_id)
        return [key for key in self._listed()
                if stable_id in self._merged.cover(key)]

    def hideEvent(self, event):
        self.pick.detach()
        self.pick.toggle.setChecked(False)
        super().hideEvent(event)

    def checked(self) -> set:
        return {str(self.list.item(index).data(Qt.ItemDataRole.UserRole))
                for index in range(self.list.count())
                if self.list.item(index).checkState() == Qt.CheckState.Checked}

    def setChecked(self, gIds) -> None:
        wanted = {str(gId) for gId in gIds}
        for index in range(self.list.count()):
            item = self.list.item(index)
            item.setCheckState(
                Qt.CheckState.Checked
                if str(item.data(Qt.ItemDataRole.UserRole)) in wanted
                else Qt.CheckState.Unchecked)

    # -- writing ----------------------------------------------------------- #

    def choice(self) -> Choice:
        """What the list says now, for a :meth:`commit` that comes later."""
        return Choice.of(self, self.checked())

    def pending(self, group, choice: Choice | None = None) -> dict:
        """``{gId: group or None}`` still to be written for *group*.

        Empty unless the list was loaded for this row: a list left over from
        another row must never be written onto this one.
        """
        group = _key(group)
        choice = choice or self.choice()
        if not choice.isFor(group):
            return {}
        changes = {gId: group for gId in choice.checked - choice.initial}
        changes.update({gId: None for gId in choice.initial - choice.checked})
        if self._kind == SURFACE:
            changes = choice.merged.expand(changes)
        return self._stillHeld(changes, group)

    # DP-7776. What another page or a connected program bound meanwhile.

    def _owners(self) -> dict:
        """``{entry: the group it is bound to now}``."""
        return {gId: _key(row.get('castellationGroup'))
                for gId, row in geometry_rows(self._configuration()).items()}

    def _stillHeld(self, changes, group) -> dict:
        """*changes* without the release of a row that has another group now."""
        owners = self._owners()
        return {gId: value for gId, value in changes.items()
                if value is not None or owners.get(gId) in (None, group)}

    def takenElsewhere(self) -> list:
        """The rows ticked here that another group took since; said once."""
        return _taken(self, self.checked() - self._initial)

    def commit(self, group, then=None, refused=None, choice=None) -> None:
        """Bind the checked rows to *group* and unbind the unchecked ones.

        *choice* is what was ticked when OK was pressed (DP-7994).

        DP-1190. *refused(result)* is called, before *then*, with the first
        binding write the facade refused -- a locked step refuses them all.
        """
        choice = choice or self.choice()
        changes = self.pending(group, choice)
        choice.finish(self)
        _patch_bindings(self._client, changes, then, refused=refused)


@dataclass(frozen=True)
class Choice:
    """What a membership list said when OK was pressed.

    DP-7994. A group is stored first and bound once it has its id. In between
    the case announces the new row, the page draws its table again and loads
    the first row into the same editors: a layer group on ``geometry`` was
    then bound by the ``pattern`` of the group "Walls", which binds nothing.
    So what is bound is what stood there at the press.
    """

    loads: int
    loaded: bool
    loadedFor: str | None
    initial: frozenset
    checked: frozenset
    merged: object

    @classmethod
    def of(cls, membership, checked) -> 'Choice':
        return cls(membership._loads, membership._loaded,
                   membership._loadedFor, frozenset(membership._initial),
                   frozenset(checked), membership._merged)

    def isFor(self, group) -> bool:
        return (self.loaded and group is not None
                and self.loadedFor in (None, group))

    def finish(self, membership) -> None:
        """The list is spent, unless it was filled for another row since."""
        if membership._loads == self.loads:
            membership._loaded = False
            membership._initial = set()


def _taken(membership, ticked) -> list:
    """The labels of the *ticked* entries another group holds now."""
    owners = membership._owners()
    taken = {entry: owners.get(entry) for entry in ticked
             if owners.get(entry) not in (None, membership._loadedFor)}
    if taken == membership._told:
        return []
    membership._told = taken
    names = {str(item.data(Qt.ItemDataRole.UserRole)): item.text()
             for item in map(membership.list.item,
                             range(membership.list.count()))}
    return [names.get(entry, entry) for entry in sorted(taken)]


def _patch_bindings(client, changes: dict, then=None, refused=None) -> None:
    """Write ``{gId: group or None}``, the refinement group of the rows."""
    _bind(client, {gId: {'castellation_group': group}
                   for gId, group in changes.items()}, then, refused)


def _bind(client, rows: dict, then=None, refused=None) -> None:
    """Write ``{gId: {field: group or None}}``: one command for all of them.

    DP-8265. It was one write per face, and the window drew itself again
    after each: a part of 210 faces held it for six minutes.

    DP-1190. The answer is read: a binding a locked step refused was dropped
    in silence and the editor reported the group saved. *then* runs after
    *refused(refusal)*.
    """
    from foammesh.view.workflow_controls.lock_refusal import (
        refused as was_refused)

    rows = {str(gId): fields for gId, fields in sorted(rows.items())}
    if not rows:
        if then is not None:
            then()
        return

    def done(result) -> None:
        if refused is not None and was_refused(result):
            refused(result)
        if then is not None:
            then()

    if len(rows) == 1:
        (gId, fields), = rows.items()
        parameters = {'entity_id': gId, 'fields': fields}
    else:
        parameters = {'rows': RowFields(rows)}
    submit(client, 'geometry.items.patch', parameters, then=done)


def unbind_group(client, kind: str, group, then=None, refused=None) -> None:
    """Clear every *kind* row bound to a group that was just removed.

    Row ids are reused, so a binding left behind on a removed group is
    inherited by the next group created under the same id.
    """
    group = _key(group)
    try:
        configuration = client.configuration() or {}
    except Exception:                                        # noqa: BLE001
        configuration = {}
    changes = {gId: None for gId, row in geometry_rows(configuration).items()
               if row.get('gType') == kind
               and _key(row.get('castellationGroup')) == group}
    _patch_bindings(client, changes, then, refused=refused)
