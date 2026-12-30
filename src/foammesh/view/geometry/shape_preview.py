"""The Preview of the shape dialog, for a connected program (DP-9559).

``geometry.primitive.create`` and ``geometry.edit`` with ``preview`` draw the
shape in the viewport as the dialog's Preview button does, and store nothing.
"""
from __future__ import annotations

from foammesh.db.configurations_schema import GeometryType, Shape
from foammesh.rendering.vtk_loader import hexPolyData, polyDataToActor


def shape_poly_data(row):
    """What is drawn for the volume *row*, or None for one that has none."""
    from foammesh.view.geometry.geometry_manager import GeometryManager

    if row.value('gType') != GeometryType.VOLUME.value:
        return None
    if row.value('shape') == Shape.HEX6.value:
        return hexPolyData(row.vector('point1'), row.vector('point2'))
    return GeometryManager._surfaceToPolyData(None, row, row)


class ShapePreview:
    """The one shape drawn; the next takes its place."""

    def __init__(self, view):
        self._view = view
        self._actor = None

    def isShown(self) -> bool:
        return self._actor is not None

    def __call__(self, row=None) -> bool:
        """Draw *row*, or with None take the drawing away."""
        if row is None and self._actor is None:
            return False
        if self._actor is not None:
            self._view.removeActor(self._actor)
            self._actor = None
        found = None if row is None else shape_poly_data(row)
        if found is not None:
            from foammesh.view.geometry.volume_dialog import VolumeDialog
            self._actor = polyDataToActor(found)
            VolumeDialog.previewLook(self._actor)
            self._view.addActor(self._actor)
        self._view.refresh()
        return self._actor is not None
