"""A vector drawing's shapes as a bitmap, for a format without opacity.

DP-8194. EPS and PostScript cannot lay one see-through face over another.
Drawn in pale solid colours, two bodies at one place tore each other to
pieces, and what stands behind a nearly solid face lay over it. So the shapes
are painted here far to near with their opacity, as SVG and PDF hold them, and
the file gets the picture; its texts stay texts.
"""
from __future__ import annotations

import numpy as np
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPolygonF

from foammesh.core.gmsh.vector_export import _beyond

#: The most dots painted at once (a picture of 3.75 million at 4 x 4 each).
_MOST = 60e6


def painted(scene, ordered) -> np.ndarray:
    """The shapes of *scene* in the *ordered* order: (rows, columns, 3) bytes.

    Painted without smoothing, which would draw the seam between two
    see-through faces, and brought down to half: two dots for one of the
    window, one for a very large window.
    """
    fine = 4 if 16 * scene.width * scene.height <= _MOST else 2
    across, up = round(scene.width * fine), round(scene.height * fine)
    picture = QImage(across, up, QImage.Format.Format_RGB32)
    picture.fill(_colour(scene.background))
    painter = QPainter(picture)
    try:
        painter.scale(fine, fine)
        for _depth, kind, index in ordered:
            if kind == 0:
                _d, corners, fill, edge, width = scene.polygons[index]
                painter.setPen(_pen(edge, width))
                painter.setBrush(_colour(fill) if fill
                                 else Qt.BrushStyle.NoBrush)
                face = QPolygonF(
                    [QPointF(x, y) for x, y in np.asarray(corners).tolist()])
                painter.drawPolygon(face)
                more = _beyond(fill)
                if more:
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(_colour(more))
                    painter.setCompositionMode(
                        QPainter.CompositionMode.CompositionMode_Plus)
                    painter.drawPolygon(face)
                    painter.setCompositionMode(
                        QPainter.CompositionMode.CompositionMode_SourceOver)
            elif kind == 1:
                _d, ends, colour, width = scene.lines[index]
                painter.setPen(_pen(colour, width))
                painter.drawLine(*(QPointF(x, y)
                                   for x, y in np.asarray(ends).tolist()))
            else:
                _d, place, colour, size = scene.points[index]
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(_colour(colour))
                painter.drawEllipse(QPointF(*map(float, place)),
                                    size / 2.0, size / 2.0)
    finally:
        painter.end()
    picture = picture.scaled(
        across // 2, up // 2, Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation
    ).convertToFormat(QImage.Format.Format_RGB888)
    rows = np.frombuffer(picture.constBits(), np.uint8).reshape(
        picture.height(), picture.bytesPerLine())
    return rows[:, :3 * picture.width()].reshape(
        picture.height(), picture.width(), 3).copy()


def _colour(colour) -> QColor:
    return QColor.fromRgbF(*(min(1.0, max(0.0, float(c))) for c in colour))


def _pen(colour, width):
    if not colour:
        return Qt.PenStyle.NoPen
    return QPen(_colour(colour), float(width), Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.FlatCap, Qt.PenJoinStyle.RoundJoin)
