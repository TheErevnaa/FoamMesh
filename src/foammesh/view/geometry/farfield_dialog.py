"""Geometry > Farfield...: the one farfield record, edited from the Geometry page.

Plan 37 (user request after UF13/UF14): "add a Farfield entry to the Geometry
page". The farfield -- a box, sphere or cylinder around the model with the
bodies cut out of it -- is one authored record, ``gmsh/farfield``, read by
both engines through ``farfield_spec.read`` (plans/evidence/plan37/
farfield-spec.md). Until now it could be switched on only among the Gmsh
import-and-healing settings on Preparation, and a snappy case could only read
a note about it.

This dialog is not a Geometry-page primitive (DP-668 keeps the Add dialog's
box, sphere and cylinder as refinement and zone shapes): it edits the same
facade fields the Gmsh panel edits, through ``configuration.patch``, so there
is no second store to drift. Every control is the registry's own
``FieldEditor``; which of them are offered follows the shape and centre mode
as they are changed (``farfield_spec.leaves_read``), and a spec the engines
would refuse -- a zero axis, a sphere too small to hold the geometry -- is
said here and cannot be accepted.
"""
from __future__ import annotations

from dataclasses import replace

import qasync
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout,
                               QGridLayout, QHBoxLayout, QLabel, QVBoxLayout, QWidget)

from foammesh.core import display_unit
from foammesh.core.mesh import farfield_spec, fluid_domain
from foammesh.core.naming import humanise_option
from foammesh.view.theming.metrics import align_unit_column, apply_form_metrics
from foammesh.view.workflow_controls.field_widgets import (
    FieldEditor, add_editor_row)
from foammesh.view.widgets.info_hint import InfoHint

PREFIX = 'gmsh.describe_geometry.'

#: Field id -> the ``gmsh/farfield`` leaf it writes. The Gmsh panel renders
#: the same ids (``ui_location == workflow.gmsh.describe_geometry``).
FIELDS = (
    (PREFIX + 'enabled', 'enabled'),
    (PREFIX + 'shape', 'shape'),
    (PREFIX + 'centre_mode', 'centreMode'),
    (PREFIX + 'centre.x', 'centre'),
    (PREFIX + 'centre.y', 'centre'),
    (PREFIX + 'centre.z', 'centre'),
    (PREFIX + 'padding', 'padding'),
    (PREFIX + 'radius', 'radius'),
    (PREFIX + 'length', 'length'),
    (PREFIX + 'axis.x', 'axis'),
    (PREFIX + 'axis.y', 'axis'),
    (PREFIX + 'axis.z', 'axis'),
    # DP-9111, DP-9379: a box side by side.
    (PREFIX + 'each_side', 'eachSide'),
    *((f'{PREFIX}sides.{axis}_{end}.{leaf}', 'sides')
      for axis in 'xyz' for end in ('min', 'max')
      for leaf in farfield_spec.SIDE_LEAVES),
)
EACH_SIDE = PREFIX + 'each_side'
#: Plan 54 W2 (R0 decision 18). Stored under ``gmsh/farfield`` and drawn by
#: the healing panel until now: which of the volumes the outer-domain cut
#: leaves is meshed. It is edited here, with the rest of the outer domain,
#: and is not part of the ``FarfieldSpec`` (the Gmsh runner reads it).
SEALED_CAVITIES = PREFIX + 'sealed_cavities'
SEALED_CAVITIES_GMSH_ONLY = (
    'Read by the Gmsh mesher only: snappyHexMesh meshes the region its '
    'inside point names.')
ENABLED = PREFIX + 'enabled'
SHAPE = PREFIX + 'shape'
CENTRE_MODE = PREFIX + 'centre_mode'
ALWAYS = ('enabled', 'shape', 'centreMode')
#: DP-6617. The padding's unit, spelled out, and what it means.
PADDING_UNIT = '× model diagonal'
PADDING_TIP = ('Padding is counted in model diagonals: 2 puts two lengths of '
               'the diagonal of the bounding box of the geometry between the '
               'geometry and each side of the box.')
PARAGRAPH = chr(10) * 2

def spec_from_values(values: dict) -> farfield_spec.FarfieldSpec:
    """A ``FarfieldSpec`` from field-id values (the dialog's or the store's)."""
    leaves: dict = {}
    for field_id, leaf in FIELDS:
        if field_id not in values:
            continue
        value = values[field_id]
        if leaf in ('centre', 'axis'):
            leaves.setdefault(leaf, {})[field_id.rsplit('.', 1)[-1]] = value
        elif leaf == 'sides':
            side, part = field_id.split('.')[-2:]
            leaves.setdefault(leaf, {}).setdefault(
                side[0] + humanise_option(side[2:]), {})[part] = value
        else:
            leaves[leaf] = value
    for leaf in ('centre', 'axis'):
        if leaf in leaves:
            part = leaves[leaf]
            default = (0.0, 0.0, 0.0) if leaf == 'centre' else (1.0, 0.0, 0.0)
            leaves[leaf] = tuple(
                part.get(axis, default[index])
                for index, axis in enumerate('xyz'))
    return farfield_spec.FarfieldSpec.from_values(leaves)


def read_spec(client) -> farfield_spec.FarfieldSpec:
    """The case's farfield, read through the facade client's fields."""
    ids = tuple(field_id for field_id, _leaf in FIELDS)
    try:
        values = client.field_values(ids)
    except Exception:                                        # noqa: BLE001
        return farfield_spec.FarfieldSpec()
    return spec_from_values(values)


def lock_text(error) -> str:
    """UF5: why the write was refused, and the way through (unlock)."""
    details = getattr(error, 'details', None) or {}
    titles = [str(title) for title in (details.get('titles') or ())]
    what = ', '.join(titles) if titles else 'A meshing step'
    verb = 'is' if len(titles) <= 1 else 'are'
    if details.get('reason') == 'finished':
        # DP-7085. Proceed locked it; no mesh was made from it.
        return (f'Not saved: {what} {verb} locked, because '
                f'{"it was" if len(titles) <= 1 else "they were"} finished '
                'with Proceed. Unlock the step (press the padlock on its tab) '
                'to change it; the results after it are discarded.')
    if details.get('reason') == 'no_mesh':                       # DP-8033
        return (f'Not saved: {what} {verb} locked, because a run used this '
                'outer domain. There is no mesh any more. Unlock the step '
                '(press the padlock on its tab) to change it.')
    return (f'Not saved: {what} {verb} locked, because the mesh on disk was '
            'made with this outer domain. Unlock the step (press the padlock '
            'on its tab) to change it; the results after it are discarded.')


class FarfieldDialog(QDialog):
    """Switch the farfield on or off and say its shape and size."""

    #: Emitted after the facade accepted the edit.
    farfieldChanged = Signal()

    def __init__(self, client, parent=None, *, bounds=None):
        """*bounds* is the model extent in Gmsh order (``xmin ymin zmin xmax
        ymax zmax``, metres) or ``None`` when there is no geometry yet."""
        super().__init__(parent)
        self.setObjectName('farfieldDialog')
        # Plan 54 W4 (Q10). "Outer domain" in the window; the code and the
        # stored record keep "farfield".
        self.setWindowTitle(self.tr('Outer domain'))
        self._client = client
        self._bounds = list(bounds) if bounds is not None else None
        self._editors: dict[str, FieldEditor] = {}
        self._loaded: dict = {}

        self._fitTimer = QTimer(self)
        self._fitTimer.setSingleShot(True)
        self._fitTimer.setInterval(0)
        self._fitTimer.timeout.connect(self._fitContents)

        outer = QVBoxLayout(self)
        intro = InfoHint(self.tr(
            'The outer domain of an external flow: a box, sphere or '
            'cylinder of air around the geometry, with the bodies cut out '
            'of it. It is stored with the case and built by the mesher when '
            'the mesh is made.'), self)
        intro.setObjectName('farfieldDialogIntro')

        form_host = QWidget(self)
        self._form = QFormLayout(form_host)
        apply_form_metrics(self._form)
        # DP-6617 (dialog review 2026-12-04). Labels left-aligned and flush
        # with the intro above, not right-aligned in a narrow centre band.
        self._form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft
                                     | Qt.AlignmentFlag.AlignVCenter)
        margins = self._form.contentsMargins()
        self._form.setContentsMargins(0, margins.top(), margins.right(),
                                      margins.bottom())
        self._cells: dict = {}
        for field_id in (*(f for f, leaf in FIELDS if leaf != 'sides'),
                         'sides', SEALED_CAVITIES):
            if field_id == 'sides':
                self._addSides(form_host)
                continue
            editor = FieldEditor(client.descriptor(field_id), self)
            row = QHBoxLayout()
            add_editor_row(row, editor)       # DP-2873: compact numbers
            cell = QWidget(form_host)
            cell.setLayout(row)
            self._form.addRow(editor.label, cell)
            editor.setRow(self._form, cell)
            editor.valueChanged.connect(self._changed)
            self._editors[field_id] = editor
            self._cells[field_id] = cell
        outer.addWidget(form_host)
        # 2026-12-15: the intro is an instruction; its (i) mark sits on the
        # first row, beside "Enclose in outer domain".
        first = self._cells[FIELDS[0][0]].layout()
        first.addWidget(intro, 0, Qt.AlignmentFlag.AlignVCenter)
        # DP-6617. "diagonals" alone did not say of what.
        padding = self._editors[PREFIX + 'padding']
        padding.unit_label.setText(self.tr(PADDING_UNIT))
        padding.unit_label.setToolTip(self.tr(PADDING_TIP))
        padding.label.setToolTip(PARAGRAPH.join(
            part for part in (self.tr(PADDING_TIP), padding.label.toolTip()) if part))

        self._fitNote = QLabel(self)
        self._fitNote.setObjectName('farfieldDialogFitNote')
        self._fitNote.setWordWrap(True)
        self._fitNote.hide()
        outer.addWidget(self._fitNote)

        self._problems = QLabel(self)
        self._problems.setObjectName('farfieldDialogProblems')
        self._problems.setWordWrap(True)
        self._problems.setProperty('foammeshStatus', 'error')
        self._problems.hide()
        outer.addWidget(self._problems)

        # Plan 37 UF5. A write to a locked step is refused by the facade; the
        # refusal is said here, under the fields it refused, and the dialog
        # stays open with what was typed.
        self._lockNotice = QLabel(self)
        self._lockNotice.setObjectName('farfieldDialogLockNotice')
        self._lockNotice.setWordWrap(True)
        self._lockNotice.setProperty('foammeshStatus', 'error')
        self._lockNotice.hide()
        outer.addWidget(self._lockNotice)

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel, self)
        self._buttons.setObjectName('farfieldDialogButtons')
        self._ok = self._buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._ok.setObjectName('farfieldDialogOk')
        self._buttons.button(
            QDialogButtonBox.StandardButton.Cancel).setObjectName(
                'farfieldDialogCancel')
        self._buttons.accepted.connect(self._okClicked)
        self._buttons.rejected.connect(self.reject)
        outer.addWidget(self._buttons)

        self.load()

    def _addSides(self, form_host) -> None:
        """DP-9111, DP-9379. A line for each side of the box, and the limits
        and the size that come out, whatever the shape."""
        self._sidesTable = QWidget(form_host)
        self._sidesTable.setObjectName('farfieldDialogSides')
        grid = QGridLayout(self._sidesTable)
        grid.setContentsMargins(0, 0, 0, 0)
        for column, text in enumerate((
                self.tr('Distance'), self.tr('Patch name'), self.tr('Type')), 1):
            head = QLabel(text, self._sidesTable)
            grid.addWidget(head, 0, column)
            if column == 1:
                head.setToolTip(self.tr(PADDING_TIP))
        # The lines have labels of their own; the editors keep theirs here.
        names = QWidget(self._sidesTable)
        names.hide()
        for field_id, leaf in FIELDS:
            if leaf != 'sides':
                continue
            side, part = field_id.split('.')[-2:]
            label = side[0] + humanise_option(side[2:])
            line = 1 + farfield_spec.primitives().SIDES.index(label)
            column = 1 + farfield_spec.SIDE_LEAVES.index(part)
            if column == 1:
                grid.addWidget(QLabel(farfield_spec.primitives().side_title(
                    label), self._sidesTable), line, 0)
            editor = FieldEditor(self._client.descriptor(field_id), self)
            editor.label.setParent(names)
            cell = QWidget(self._sidesTable)
            row = QHBoxLayout(cell)
            row.setContentsMargins(0, 0, 0, 0)
            add_editor_row(row, editor)
            grid.addWidget(cell, line, column)
            if part == 'distance':
                editor.unit_label.setText('\u00d7')
                editor.unit_label.setToolTip(self.tr(PADDING_TIP))
            elif part == 'name':
                editor.editor.setPlaceholderText(
                    farfield_spec.primitives().side_name(label))
            editor.valueChanged.connect(self._changed)
            self._editors[field_id] = editor
            self._cells[field_id] = cell
        self._form.addRow(self._sidesTable)

        self._limits = QLabel(form_host)
        self._limits.setObjectName('farfieldDialogLimits')
        self._limits.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self._form.addRow(self.tr('Limits and size'), self._limits)

    def limitsText(self) -> str:
        """From, to and size on each axis; empty with nothing to show."""
        spec = self.spec()
        if self._bounds is None or not spec.enabled or self.problems():
            return ''
        from foammesh.core.mesh.snappy_farfield import primitive_bounds
        try:
            limits = primitive_bounds(spec.resolve(self._bounds))
        except ValueError:
            return ''
        return '\n'.join(
            self.tr('{0}: {1} to {2}, size {3}').format(
                name.upper(),
                display_unit.format_length(limits[2 * at], unit=False),
                display_unit.format_length(limits[2 * at + 1]),
                display_unit.format_length(
                    limits[2 * at + 1] - limits[2 * at]))
            for at, name in enumerate('xyz'))

    # -- reading ------------------------------------------------------------ #

    def load(self) -> None:
        values = self._client.field_values(tuple(self._editors))
        self._loaded = {}
        for field_id, editor in self._editors.items():
            value = values.get(field_id, editor.descriptor.default)
            editor.set_value(value)
            # What the editor shows, so an unchanged control writes nothing.
            self._loaded[field_id] = editor.value()
        self._lockNotice.hide()
        self._refresh()

    def editor(self, field_id: str) -> FieldEditor:
        return self._editors[field_id]

    def values(self) -> dict:
        return {field_id: editor.value()
                for field_id, editor in self._editors.items()}

    def spec(self) -> farfield_spec.FarfieldSpec:
        return spec_from_values(self.values())

    def shownFieldIds(self) -> tuple[str, ...]:
        return tuple(field_id for field_id, editor in self._editors.items()
                     if editor.applies())

    def problems(self) -> list[str]:
        return farfield_spec.check(self.spec(), self._bounds)

    def _ownFluid(self) -> list:
        """The fluid volumes the model brings, on the Gmsh mesher."""
        try:
            return (fluid_domain.own_fluid(self._client.configuration())
                    if self._onGmsh() else [])
        except Exception:                                   # noqa: BLE001
            return []

    def pendingPatch(self) -> dict:
        """The edited fields the store does not hold yet.

        Only what was changed: an untouched radius on a box is not rewritten,
        so opening and accepting the dialog stales nothing; and a control
        the chosen shape does not read is kept out, as on every field page.
        """
        return {field_id: value for field_id, value in self.values().items()
                if self._editors[field_id].applies()
                and value != self._loaded.get(field_id)}

    @staticmethod
    def _onGmsh() -> bool:
        """True on the Gmsh mesher (the one that reads sealed cavities)."""
        from foammesh.view.engine_context import (
            WHEN_GMSH, configured_engine, engine_holds)
        return engine_holds(configured_engine(), *WHEN_GMSH)

    def lockNotice(self) -> QLabel:
        return self._lockNotice

    def problemsLabel(self) -> QLabel:
        return self._problems

    def okButton(self):
        return self._ok

    # -- live behaviour ----------------------------------------------------- #

    def _changed(self, field_id: str, _value) -> None:
        self._lockNotice.hide()
        if field_id == EACH_SIDE and self._editors[EACH_SIDE].value():
            # Every side starts where the one padding had it.
            padding = self._editors[PREFIX + 'padding'].value()
            for side_id, editor in self._editors.items():
                if side_id.endswith('.distance') and editor.value() is None:
                    editor.set_value(padding)
        if field_id in (SHAPE, CENTRE_MODE, ENABLED):
            self._fit()
        self._refresh()

    def _fit(self) -> None:
        """A sphere or cylinder chosen too small is sized to hold the model.

        ``farfield_primitives.suggest``, the rule the spec names for this: a
        new sphere or cylinder should not start out refused. Only with an
        automatic centre -- an explicit one is the user's -- and only when
        the current size would be refused for containment, or is the start
        value of an outer domain never switched on (DP-9386): 1 m and 2 m
        along X beside a 0.4 m propeller said nothing about the model.
        """
        self._fitNote.hide()
        spec = self.spec()
        if (self._bounds is None or not spec.enabled
                or spec.shape == 'box' or spec.centre_mode != 'auto'
                or spec.problems()):
            return
        base = farfield_spec.primitives()
        refused = bool(farfield_spec.check(spec, self._bounds))
        new = not self._loaded.get(ENABLED)
        radius_new = new and spec.radius == base.DEFAULT_RADIUS
        length_new = (new and spec.shape == 'cylinder'
                      and spec.length == base.DEFAULT_LENGTH)
        if not (refused or radius_new or length_new):
            return
        axis = None
        if length_new and tuple(spec.axis) == tuple(base.DEFAULT_AXIS):
            spans = [self._bounds[at + 3] - self._bounds[at]
                     for at in range(3)]
            longest = max(range(3), key=spans.__getitem__)
            if spans[longest] > 1.2 * spans[0]:
                axis = tuple(float(at == longest) for at in range(3))
                spec = replace(spec, axis=axis)
        sized = farfield_spec.fitted(spec, self._bounds)
        radius, length = display_unit.proposed(             # DP-8478
            (sized.radius, sized.length), self._bounds[:3], self._bounds[3:])
        if axis is not None:
            for name, value in zip('xyz', axis):
                self._editors[PREFIX + 'axis.' + name].set_value(value)
        if refused or radius_new:
            self._editors[PREFIX + 'radius'].set_value(radius)
        if spec.shape == 'cylinder' and (refused or length_new):
            self._editors[PREFIX + 'length'].set_value(length)
        self._fitNote.setText(self.tr(
            'Sized to hold the geometry with room around it; change it if you '
            'need a different size.'))
        self._fitNote.show()

    def _engineRefusal(self, spec) -> str:
        """Why the chosen mesher cannot build *spec* on this geometry."""
        from foammesh.app import app
        from foammesh.core.geometry import GeometryArtifactStore
        from foammesh.core.geometry.store import is_cad_entry
        from foammesh.view.engine_context import read_engine

        try:
            engine = read_engine(self._client.checkout())
            entries = list(GeometryArtifactStore(app.project.path).entries())
        except Exception:                                    # noqa: BLE001
            return ''
        if not entries or any(is_cad_entry(entry) for entry in entries):
            return ''
        answer = farfield_spec.support(spec, engine,
                                       farfield_spec.TESSELLATED)
        if answer.supported:
            return ''
        return self.tr('{0}.').format(
            answer.reason[:1].upper() + answer.reason[1:])

    def _refresh(self) -> None:
        """Offer what the shape reads; say what would be refused."""
        spec = self.spec()
        read = set(ALWAYS) | set(farfield_spec.leaves_read(
            spec.shape, spec.centre_mode, spec.each_side))
        if spec.sided:
            read.discard('centreMode')      # a distance is from the model
        for field_id, leaf in FIELDS:
            editor = self._editors[field_id]
            applies = leaf in read
            reason = '' if applies else self.tr(
                'The outer domain {0} does not read this.').format(spec.shape)
            if editor.applies() != applies:
                editor.setApplicability(applies, reason)
        sealed = self._editors.get(SEALED_CAVITIES)
        if sealed is not None:
            gmsh = self._onGmsh()
            if sealed.applies() != gmsh:
                sealed.setApplicability(
                    gmsh, '' if gmsh else self.tr(SEALED_CAVITIES_GMSH_ONLY))
        align_unit_column((self._form,))
        self._form.setRowVisible(self._sidesTable, spec.sided)
        limits = self.limitsText()
        self._limits.setText(limits)
        self._form.setRowVisible(self._limits, bool(limits))
        self._enableUnderTick(spec.enabled)

        problems = self.problems()
        said = [self.tr('Not accepted: {0}.').format(problem)
                for problem in problems]
        refusal = '' if problems else self._engineRefusal(spec)
        if refusal:  # DP-9177: said here, not first by Generate
            said.append(refusal)
        fluid = self._ownFluid() if spec.enabled else []
        if fluid:  # DP-9457
            said.append(self.tr(fluid_domain.conflict(fluid)))
        self._problems.setText('\n'.join(said))
        self._problems.setVisible(bool(said))
        self._ok.setEnabled(not problems)

        self._fitContents()
        # Rows just shown settle their heights on the next pass of the
        # event loop; fit again once they have.
        self._fitTimer.start()

    def _enableUnderTick(self, enabled: bool) -> None:
        """DP-6617. The rows under "Enclose in farfield" grey while it is off.

        They looked live with the tick off. The values are kept (and are
        not written: an untouched row is not in the patch).
        """
        for field_id, editor in self._editors.items():
            if field_id == ENABLED:
                continue
            editor.label.setEnabled(bool(enabled) and editor.applies())
            cell = self._cells.get(field_id)
            if cell is not None:
                cell.setEnabled(bool(enabled))

    def _fitContents(self) -> None:
        """Grow to what the fields and the notes under them need.

        Plan 37 UF20. A top-level window does not follow a word-wrapped
        label's height-for-width, so a "Not accepted" line or a support
        note appearing under the fields took its height out of the rows
        above: live, the shape, centre and radius were drawn clipped to half
        their height while the refusal named the radius. Grow only, so a
        dialog the user made larger keeps its size.
        """
        if not self.isVisible():
            return
        layout = self.layout()
        layout.activate()
        # Plan 37 UF20 follow-up, MEASURED live (FOLLOWUP_WALK.md DP
        # candidate 5): the cylinder rows widen the form, and the dialog kept
        # the width the box had -- 332 px against a 364 px size hint -- so
        # the radius spinbox was drawn clipped ("2.0920025C"). Grow the width
        # to the size hint too (within the screen), then the height for it.
        width = self.width()
        hint = layout.totalSizeHint().width()
        screen = self.screen()
        if screen is not None:
            hint = min(hint, screen.availableGeometry().width())
        width = max(width, hint)
        need = (layout.totalHeightForWidth(width)
                if layout.hasHeightForWidth()
                else layout.totalSizeHint().height())
        if width > self.width() or need > self.height():
            self.resize(width, max(need, self.height()))

    def showEvent(self, event) -> None:
        # The first size is the layout's size hint, which leaves out the
        # wrapped intro's height-for-width as well.
        super().showEvent(event)
        self._fitContents()

    # -- writing ------------------------------------------------------------ #

    @qasync.asyncSlot()
    async def _okClicked(self):
        if await self.save():
            self.accept()

    async def save(self) -> bool:
        """Write the edit through the facade; ``True`` once it is accepted."""
        if self.problems():
            self._refresh()
            return False
        patch = self.pendingPatch()
        if not patch:
            return True
        from foammesh.core.facade.domain_operations import TaskLockedError
        from foammesh.core.facade.errors import FacadeError

        try:
            result = await self._client.run('configuration.patch',
                                             {'patch': patch})
        except TaskLockedError as error:
            self._lockNotice.setText(self.tr(lock_text(error)))
            self._lockNotice.show()
            self._fitContents()
            return False
        except FacadeError as error:
            self._problems.setText(self.tr('Not saved: {0}').format(error))
            self._problems.show()
            self._fitContents()
            return False
        if getattr(result, 'status', 'accepted') != 'accepted':
            self._problems.setText(self.tr('Not saved: {0}').format(
                getattr(result, 'message', '') or 'the edit was refused'))
            self._problems.show()
            self._fitContents()
            return False
        self.load()
        self.farfieldChanged.emit()
        return True


async def switch_off(client) -> None:
    """Turn the farfield off, keeping its shape and size (Remove on the list).

    Raises what the facade raises -- a locked step refuses it like any other
    edit of the record.
    """
    result = await client.run('configuration.patch',
                              {'patch': {ENABLED: False}})
    if getattr(result, 'status', 'accepted') != 'accepted':
        from foammesh.core.facade.errors import FacadeError

        raise FacadeError(str(getattr(result, 'message', '')
                              or 'the outer domain could not be switched off'))
