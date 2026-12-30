"""The line that says a flow inside a model has no inlet and no outlet.

The same on Layers and on Export, for both meshers, with the way to Geometry,
where the purpose of a boundary is set.
"""
from __future__ import annotations

import html

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel

from foammesh.app import app
from foammesh.core.geometry.boundary_roles import only_walls_sentence


def open_geometry() -> bool:
    """Stand on the Geometry step."""
    from foammesh.db.configurations_schema import Step

    navigation = getattr(getattr(app, 'window', None), '_navigationView', None)
    opener = getattr(navigation, 'openStep', None)
    return bool(opener(Step.GEOMETRY)) if opener is not None else False


def outer_domain_on(client) -> bool:
    """Whether the flow is round the model, in an outer domain."""
    from foammesh.core.mesh import farfield_spec
    from foammesh.view.configuration_read import configuration_view

    try:
        return farfield_spec.read(configuration_view(client)).enabled
    except Exception:                            # noqa: BLE001 - advisory only
        return False


def seeds_inside_the_model(client) -> bool:
    """Whether the case has fluid regions and every one is inside the model.

    With snappyHexMesh nothing else tells a flow in a pipe from one round it.
    False while a large model is still being measured.
    """
    from foammesh.view.configuration_read import configuration_view

    manager = getattr(getattr(app, 'window', None), 'geometryManager', None)
    ask = getattr(manager, 'classifySeed', None)
    if ask is None:
        return False
    try:
        points = [
            [float(value) for value in region.vector('point')]
            for region in dict(configuration_view(client).getElements(
                'region') or {}).values()
            if str(getattr(region.value('type'), 'value',
                           region.value('type'))) == 'fluid']
        return bool(points) and all(ask(point) == 'inside' for point in points)
    except Exception:                            # noqa: BLE001 - advisory only
        return False


class OnlyWallsNote(QLabel):
    """Hidden until :meth:`say` is given a model that is walls alone."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('onlyWallsNote')
        self.setWordWrap(True)
        self.setProperty('foammeshStatus', 'warning')
        self.setTextFormat(Qt.TextFormat.RichText)
        self.setTextInteractionFlags(
            Qt.TextInteractionFlag.LinksAccessibleByMouse
            | Qt.TextInteractionFlag.LinksAccessibleByKeyboard)
        self.setVisible(False)
        self.linkActivated.connect(lambda _href: open_geometry())

    def say(self, boundaries) -> str:
        """Say it of *boundaries*, ``(name, role)``; nothing for ``()``."""
        text = only_walls_sentence(boundaries)
        self.setText('' if not text else '{0} <a href="geometry">{1}</a>'.format(
            html.escape(self.tr(text)),
            html.escape(self.tr('Set them on Geometry.'))))
        self.setAccessibleName(text)
        self.setVisible(bool(text))
        return text
