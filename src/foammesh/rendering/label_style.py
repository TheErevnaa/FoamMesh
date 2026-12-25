#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""The font and size of every label drawn on the model (Plan 43 LY15, section 5).

The legend, the worst values on the model, the selected-cell tag and the
statistics caption share one font and one size.  The choice is part of the
colour standard (``AppSettings.getLabelStyle``), so the CLI and the API draw
the same labels.  The app's own UI font (``SettingKey.UI_FONT``) is separate.

No Qt here: the style is applied to ``vtkTextProperty`` objects, and the
vector writers read the family and the size from the same place.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

#: Font key -> the label a menu shows (each item is set in its own face).
FONTS = {
    'pretendard': 'Pretendard',
    'arial': 'Arial',
    'times': 'Times New Roman',
    'courier': 'Courier New',
}
#: Size key -> (menu label, multiplier of the size the label was built with).
SIZES = {
    'small': ('Small', 0.88),
    'normal': ('Normal', 1.0),
    'large': ('Large', 1.25),
    'xlarge': ('Extra large', 1.5),
}
DEFAULT_FONT = 'pretendard'
DEFAULT_SIZE = 'normal'

#: The family name each vector format writes for a font.  Pretendard is not a
#: PostScript or PDF base font, so those two fall back to Helvetica; the SVG
#: names Pretendard first and lets the viewer fall back.
SVG_FAMILY = {
    'pretendard': 'Pretendard, Helvetica, Arial, sans-serif',
    'arial': 'Arial, Helvetica, sans-serif',
    'times': "'Times New Roman', Times, serif",
    'courier': "'Courier New', Courier, monospace",
}
POSTSCRIPT_FONT = {
    'pretendard': 'Helvetica', 'arial': 'Helvetica',
    'times': 'Times-Roman', 'courier': 'Courier',
}


@dataclass(frozen=True)
class LabelStyle:
    font: str = DEFAULT_FONT
    size: str = DEFAULT_SIZE

    @property
    def factor(self) -> float:
        return SIZES[self.size][1]

    def as_dict(self) -> dict:
        return {'font': self.font, 'size': self.size, 'factor': self.factor}


def text_writer():
    """The writer of every label, or None. It writes a text as it stands.

    DP-8611. Once the whole ``vtk`` package was loaded before the first label
    (opening a CAD model loads it), VTK gave "max |d|" to Matplotlib as a
    formula: | parts the columns of a table there. The bars went, and the
    line was cut in the picture, being twice as wide.
    """
    from vtkmodules import vtkRenderingFreeType        # noqa: F401
    from vtkmodules.vtkRenderingCore import vtkTextRenderer

    writer = vtkTextRenderer.GetInstance()
    if writer is not None:
        writer.SetDefaultBackend(vtkTextRenderer.FreeType)
    return writer


_text_sizes: dict = {}


def text_size(style, text: str, dpi: int = 72) -> tuple:
    """``(width, height)`` in pixels of *text*, or (0, 0).

    The largest it takes on the screen or in a picture of 2 or 4 times its
    size: the letters are not exactly twice as wide there, and a caption ran
    to the edge of its plate (DP-8661).
    """
    from vtkmodules.vtkRenderingCore import vtkTextProperty

    writer, points = text_writer(), int(style.GetFontSize())
    if not text or writer is None:
        return 0, 0
    key = (text, points, style.GetFontFamilyAsString(), style.GetFontFile(),
           style.GetBold(), style.GetItalic(), style.GetLineSpacing(), dpi)
    if key not in _text_sizes:
        if len(_text_sizes) > 2000:
            _text_sizes.clear()
        # A copy: a change of the label's own style draws it anew.
        probe, box, found = vtkTextProperty(), [0, 0, 0, 0], (0.0, 0.0)
        probe.ShallowCopy(style)
        for scale in (1, 2, 4):
            probe.SetFontSize(points * scale)
            if writer.GetBoundingBox(probe, text, box, dpi):
                found = (max(found[0], (box[1] - box[0] + 1) / scale),
                         max(found[1], (box[3] - box[2] + 1) / scale))
        _text_sizes[key] = found
    return _text_sizes[key]


def _bare(style):
    """A copy of *style* that draws its letters only, in white."""
    from vtkmodules.vtkRenderingCore import vtkTextProperty

    probe = vtkTextProperty()
    probe.ShallowCopy(style)
    probe.SetColor(1, 1, 1)
    probe.SetOpacity(1)
    probe.ShadowOff()
    probe.SetOrientation(0)
    probe.SetBackgroundOpacity(0)
    probe.SetFrame(False)
    return probe


def _look_of(style) -> tuple:
    return (style.GetFontSize(), style.GetFontFamilyAsString(),
            style.GetFontFile(), style.GetBold(), style.GetItalic(),
            style.GetLineSpacing(), style.GetJustification(),
            style.GetVerticalJustification(),
            style.GetBackgroundOpacity() > 0, style.GetFrame(),
            style.GetFrameWidth())


_lines: dict = {}
_widths: dict = {}


def step_aside(box, taken, size, apart: float = 4.0) -> tuple:
    """``(dx, dy)``: the least move that takes *box* off all of *taken* and
    leaves it in the picture of *size*; ``(0, 0)`` where there is none, and
    for a box that is not in the picture at all (DP-8832). Boxes are
    ``(x0, y0, x1, y1)`` in pixels."""
    x0, y0, x1, y1 = box
    wide, high = size

    def free(dx, dy) -> bool:
        return not any(
            b[0] < x1 + dx + apart - 1e-6 and x0 + dx < b[2] + apart - 1e-6
            and b[1] < y1 + dy + apart - 1e-6
            and y0 + dy < b[3] + apart - 1e-6 for b in taken)

    if (x1 <= 0 or y1 <= 0 or x0 >= wide or y0 >= high or free(0.0, 0.0)):
        return 0.0, 0.0
    across = [0.0] + [d for b in taken
                      for d in (b[2] + apart - x0, b[0] - apart - x1)]
    along = [0.0] + [d for b in taken
                     for d in (b[3] + apart - y0, b[1] - apart - y1)]
    moves = sorted(((dx, dy) for dx in across for dy in along
                    if (not dx or 0 <= x0 + dx and x1 + dx <= wide)
                    and (not dy or 0 <= y0 + dy and y1 + dy <= high)),
                   key=lambda move: move[0] ** 2 + move[1] ** 2)
    return next((move for move in moves if free(*move)), (0.0, 0.0))


def line_places(style, count: int, dpi: int = 72) -> tuple:
    """``(x, (y, ...))``: how far a text of *count* lines is moved sideways by
    its plate, and the foot of the letters of each of its lines, as VTK draws
    them: pixels from the text's place, y up (DP-8713)."""
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkCommonDataModel import vtkImageData

    key = (count, dpi, *_look_of(style))
    if key in _lines:
        return _lines[key]
    writer, found = text_writer(), []
    size = style.GetFontSize() * dpi / 72.0
    if writer is None:
        return 0.0, tuple(1.2 * size * row for row in range(count - 1, -1, -1))
    plated = _bare(style)
    plated.SetBackgroundColor(0, 0, 0)
    plated.SetBackgroundOpacity(1 if style.GetBackgroundOpacity() > 0 else 0)
    plated.SetFrame(style.GetFrame())
    plated.SetFrameColor(0, 0, 0)
    for probe in (_bare(style), plated):
        image, room = vtkImageData(), [0, 0]
        writer.RenderString(probe, '\n'.join('H' * count), image, room, dpi)
        x0, x1, y0, y1 = image.GetExtent()[:4]
        dots = vtk_to_numpy(image.GetPointData().GetScalars()).reshape(
            y1 - y0 + 1, x1 - x0 + 1, -1)
        ink = (dots[:, :, 0] > 100) & (dots[:, :, -1] > 100)
        rows, columns = ink.any(axis=1).nonzero()[0], \
            ink.any(axis=0).nonzero()[0]
        feet = [int(row) + y0 for at, row in enumerate(rows)
                if not at or rows[at - 1] != row - 1]
        found.append((int(columns[0]) + x0 if len(columns) else 0, feet))
    if len(found[1][1]) != count:
        return 0.0, tuple(1.2 * size * row for row in range(count - 1, -1, -1))
    _lines[key] = (float(found[1][0] - found[0][0]),
                   tuple(float(foot) for foot in reversed(found[1][1])))
    return _lines[key]


def line_width(style, text: str, dpi: int = 72) -> float:
    """How wide VTK draws the line *text*, without its plate; 0 if unknown."""
    writer, box = text_writer(), [0, 0, 0, 0]
    if not text.strip() or writer is None:
        return 0.0
    key = (text, dpi, *_look_of(style))
    if key not in _widths:
        if len(_widths) > 20000:
            _widths.clear()
        _widths[key] = (float(box[1] - box[0] + 1) if writer.GetBoundingBox(
            _bare(style), text, box, dpi) else 0.0)
    return _widths[key]


def slant(style) -> tuple:
    """``(bold, italic)`` as the screen draws the letters of *style*.

    DP-8719. A font of a file has the one face that is in it, and VTK draws
    that whatever the style says. The colour scale is bold and italic by
    VTK's own choice; the window never showed it, a drawing did.
    """
    if style.GetFontFamilyAsString() == 'File':
        return False, False
    return bool(style.GetBold()), bool(style.GetItalic())


def normalise(font=None, size=None) -> LabelStyle:
    """A valid style; an unknown name falls back to the app default."""
    font = str(font or DEFAULT_FONT).lower()
    size = str(size or DEFAULT_SIZE).lower()
    return LabelStyle(font if font in FONTS else DEFAULT_FONT,
                      size if size in SIZES else DEFAULT_SIZE)


def pretendard_file() -> Path | None:
    """The bundled Pretendard font file, or None when it is not shipped."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / 'resources' / 'PretendardVariable.ttf'
        if candidate.is_file():
            return candidate
    return None


def load() -> LabelStyle:
    """The user's labels font and size, or the app standard."""
    try:
        from foammesh.settings.app_settings import appSettings

        stored = appSettings.getLabelStyle()
    except Exception:                                         # noqa: BLE001
        stored = {}
    return normalise(stored.get('font'), stored.get('size'))


def save(style: LabelStyle) -> None:
    try:
        from foammesh.settings.app_settings import appSettings

        appSettings.updateLabelStyle(font=style.font, size=style.size)
    except Exception:                                         # noqa: BLE001
        pass


def apply_font(prop, font: str) -> None:
    """Set the family of one ``vtkTextProperty``."""
    if prop is None:
        return
    font = font if font in FONTS else DEFAULT_FONT
    if font == 'arial':
        prop.SetFontFamilyToArial()
    elif font == 'times':
        prop.SetFontFamilyToTimes()
    elif font == 'courier':
        prop.SetFontFamilyToCourier()
    else:
        path = pretendard_file()
        if path is None:
            prop.SetFontFamilyToArial()
        else:
            prop.SetFontFamilyAsString('File')
            prop.SetFontFile(str(path))


def apply(prop, style: LabelStyle, base_size: int) -> None:
    """Family and size (``base_size`` x the style's multiplier) on *prop*."""
    if prop is None:
        return
    apply_font(prop, style.font)
    prop.SetFontSize(max(1, int(round(base_size * style.factor))))


def text_properties(actor) -> list:
    """Every ``vtkTextProperty`` a label actor draws with."""
    found = []
    for name in ('GetTextProperty', 'GetLabelTextProperty',
                 'GetTitleTextProperty', 'GetAnnotationTextProperty'):
        getter = getattr(actor, name, None)
        if getter is None:
            continue
        try:
            prop = getter()
        except TypeError:
            continue
        if prop is not None and all(prop is not other for other in found):
            found.append(prop)
    return found
