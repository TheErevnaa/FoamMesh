"""DP-6678. The Form field of a pair row: one control for every pair table.

A pair's form says how its two sides meet: conformal (face to face, one mesh
on both sides) or non-conformal (two meshes that do not match, joined when
the case is exported). The row stores it in ``form``; a row that stores none
has the form its meshing method makes by itself.

:class:`PairFormMixin` gives a :class:`ChildControlPanel` whose rows have
that field the same control on every page:

* a picker with the two forms, the one this method or target cannot make
  shown greyed, with one sentence under the field saying why;
* a row that states no form opens on the method's own form, and stays
  unstated unless the person picks the other one;
* the table's Form cell reads the form the pair is built in.

Nothing here is tied to periodic pairs. A panel for another kind of pair
sets ``FORM_KIND`` and mixes this in; what each method and target can build
is answered by ``surface_capabilities.form_choices``.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel

from foammesh.core.engine import surface_capabilities as capabilities
from foammesh.db import surface_intent as model

FORM_KEY = 'form'


def form_state(document, kind: str = model.PERIODIC) -> dict:
    """What the Form field offers on *document*'s method and target.

    ``choices`` are the picker's rows ``(label, value, short reason,
    enabled)``; ``default`` is the method's own form ('' with no method
    chosen); ``sentence`` is the one sentence for a form that is greyed (''
    when both are offered).
    """
    route, target = capabilities.route_target_of(
        document if isinstance(document, dict) else {})
    rows = capabilities.form_choices(route, target, kind)
    return {
        'choices': [(row['label'], row['value'], row['short'],
                     row['supported']) for row in rows],
        'default': next((row['value'] for row in rows if row['default']), ''),
        'sentence': ' '.join(row['reason'] for row in rows
                             if not row['supported']),
        'route': route, 'target': target}


class PairFormMixin:
    """The Form field of a :class:`ChildControlPanel` over pair rows.

    Listed before ``ChildControlPanel`` in the bases. The panel's collection
    must have a ``form`` field (``configurations_schema.PairForm``).
    """

    #: The kind of pair this panel's rows are (a relation kind).
    FORM_KIND = model.PERIODIC
    #: The form is picked from two words, never from the viewport.
    PLAIN_CHOICE_FIELDS = frozenset({FORM_KEY})

    def __init__(self, facade_client, collection_id: str, title: str,
                 *args, **kwargs):
        self._formStored = None
        self._formShown = ''
        self._formNote = None
        choices = dict(kwargs.pop('choices', None) or {})
        self._formState = form_state(self._formDocument(facade_client),
                                     self.FORM_KIND)
        choices.setdefault(FORM_KEY, self._translated(
            self._formState['choices']))
        super().__init__(facade_client, collection_id, title, *args,
                         choices=choices, **kwargs)
        self._syncFormNote()

    # -- what the method and the target offer ------------------------------ #

    @staticmethod
    def _formDocument(client) -> dict:
        from .child_controls import _document, _plain
        try:
            document = _document(client)
            mesh = document.get('mesh') if document is not None else None
            return {'mesh': _plain(mesh) if mesh is not None else {}}
        except Exception:                           # noqa: BLE001 - no case
            return {}

    def _translated(self, choices) -> list:
        return [(self.tr(label), value, self.tr(short) if short else '',
                 enabled) for label, value, short, enabled in choices]

    def _build_field_editor(self, key, descriptor):
        editor = super()._build_field_editor(key, descriptor)
        if key == FORM_KEY:
            self._sayFormReasons(editor.editor)
        return editor

    def _sayFormReasons(self, picker) -> None:
        """Each form's tooltip: why it is greyed, or nothing."""
        reasons = {row['value']: row['reason']
                   for row in capabilities.form_choices(
                       self._formState['route'], self._formState['target'],
                       self.FORM_KIND)}
        for index in range(picker.count()):
            reason = reasons.get(picker.itemData(index), '')
            picker.setItemData(index, self.tr(reason) if reason else '',
                               Qt.ItemDataRole.ToolTipRole)

    def formState(self) -> dict:
        """The Form field as it stands: ``choices``, ``default``,
        ``sentence``, ``route``, ``target`` and the ``note`` on screen."""
        state = dict(self._formState)
        state['choices'] = [
            {'label': label, 'value': value, 'reason': short,
             'enabled': bool(enabled)}
            for label, value, short, enabled in state['choices']]
        state['note'] = (self._formNote.text()
                         if self._formNote is not None else '')
        return state

    def formDefault(self) -> str:
        """The form a row that states none is built in ('' if unknown)."""
        return self._formState['default']

    def refreshChoices(self) -> None:
        super().refreshChoices()
        self._followForm()

    def _followForm(self) -> None:
        """Offer the forms the method and target chosen now can make."""
        if FORM_KEY not in self._descriptors:
            return
        dialog = getattr(self, '_dialog', None)
        if (dialog is not None and dialog.isVisible()) or self.isEditing():
            return                     # not under an open editor
        state = form_state(self._formDocument(self._client), self.FORM_KIND)
        if state == self._formState:
            return
        self._formState = state
        self.set_choices(FORM_KEY, self._translated(state['choices']))
        self._syncFormNote()

    def _syncFormNote(self) -> None:
        """The sentence under the field, there only while a form is greyed."""
        sentence = self._formState['sentence']
        if getattr(self, '_form', None) is None:
            return                     # the panel is not built yet
        if sentence:
            if self._formNote is None:
                self._formNote = QLabel(self.editorHost())
                self._formNote.setObjectName('pairFormNote')
                self._formNote.setWordWrap(True)
                self._formNote.hide()
            self._formNote.setText(self.tr(sentence))
            if self._annotations.get(FORM_KEY) is not self._formNote:
                self.addAnnotation(FORM_KEY, self._formNote)
        elif self._formNote is not None:
            if self._annotations.get(FORM_KEY) is self._formNote:
                del self._annotations[FORM_KEY]
                self._discard_dialog()
            self._formNote.hide()
            self._formNote.deleteLater()
            self._formNote = None

    # -- a row that states no form ------------------------------------------ #

    def _formToShow(self, stored) -> str:
        """What the picker shows for a row whose stored form is *stored*."""
        stored = model.stated_form(stored)
        if stored:
            return stored
        return self.formDefault() or model.FORM_CONFORMAL

    def fresh_value(self, key: str, descriptor):
        if key != FORM_KEY:
            return super().fresh_value(key, descriptor)
        self._formStored = None
        self._formShown = self._formToShow(None)
        return self._formShown

    def _load_selected(self) -> None:
        super()._load_selected()
        index = self._selected_index()
        editor = self._editors.get(FORM_KEY)
        if index < 0 or editor is None:
            return
        self._formStored = model.stated_form(
            self._rows[index].get(FORM_KEY)) or None
        self._formShown = self._formToShow(self._formStored)
        editor.set_value(self._formShown)

    def child_values(self) -> dict:
        values = super().child_values()
        if FORM_KEY in values:
            chosen = model.stated_form(values[FORM_KEY])
            # A row that stated no form and was left on the method's own
            # keeps stating none, so it follows the method if that changes.
            if not chosen or (self._formStored is None
                              and chosen == self._formShown):
                values[FORM_KEY] = None
            else:
                values[FORM_KEY] = chosen
        return values

    def _cell_text(self, key: str, value) -> tuple[str, str]:
        if key == FORM_KEY and not model.stated_form(value):
            value = self.formDefault()
        return super()._cell_text(key, value)
