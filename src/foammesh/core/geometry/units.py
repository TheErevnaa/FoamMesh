#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Length units and the import unit wizard heuristic.

OpenFOAM works in SI metres. STL files carry no units, so FoamMesh must let the
user declare the import unit (and warn when the geometry looks wrong for SI).
"""
from __future__ import annotations

import math
from dataclasses import dataclass

# conversion factor: 1 <unit> = N metres
UNIT_TO_M: dict[str, float] = {
    'm': 1.0,
    'cm': 0.01,
    'mm': 0.001,
    'um': 1e-6,
    'inch': 0.0254,
    'in': 0.0254,
    'ft': 0.3048,
}


def si_factor(unit: str) -> float:
    try:
        return UNIT_TO_M[unit.lower()]
    except KeyError:
        raise ValueError(f'unknown length unit: {unit!r}')


def convert_length(value: float, from_unit: str, to_unit: str = 'm') -> float:
    return value * si_factor(from_unit) / si_factor(to_unit)


def scale_polydata(polydata, factor: float):
    """Scale a surface about the origin by ``factor``.

    R207. Split out of `to_metres` because the validation reference knows its
    conversion as a number rather than a unit name: it measures the surface it
    just tessellated against the bounding box the prepared manifest recorded.
    Both callers must scale identically, so there is one filter, here.
    """
    if not factor or factor == 1.0:
        return polydata

    from vtkmodules.vtkCommonTransforms import vtkTransform
    from vtkmodules.vtkFiltersGeneral import vtkTransformPolyDataFilter

    transform = vtkTransform()
    transform.Scale(factor, factor, factor)
    scaler = vtkTransformPolyDataFilter()
    scaler.SetInputData(polydata)
    scaler.SetTransform(transform)
    scaler.Update()
    # The filter keeps cell data, so the cadFaceId tags that give snappy its
    # per-face regions survive the conversion.
    return scaler.GetOutput()


def to_metres(polydata, unit: str | None):
    """Scale a surface from its declared unit into metres.

    One implementation, used by both the artifact store and the viewport's own
    copy of the same surface. They must agree exactly: the store's artifact is
    what gets meshed and the view's polydata is what the user measures on
    screen, and a case where those two disagree about scale is worse than one
    that is uniformly wrong.

    An unknown unit returns the geometry untouched rather than guessing.
    """
    try:
        factor = si_factor(unit) if unit else 1.0
    except (KeyError, ValueError):
        return polydata
    return scale_polydata(polydata, factor)


@dataclass
class UnitSuggestion:
    unit: str
    confident: bool
    message: str


def _length_text(metres: float) -> str:
    """A length with its unit, to four significant figures (Plan 40 UXB1, #33)."""
    from foammesh.core.display_unit import significant
    from foammesh.core.quantities import unit_for
    scale, suffix = unit_for(metres)
    return f'{significant(metres * scale)} {suffix}'


def _to_check(d: float, unit: str) -> UnitSuggestion:
    """*unit* for a diagonal that metres and millimetres both can be."""
    asMetres, asMillimetres = _length_text(d), _length_text(d / 1000)
    if unit == 'm':
        return UnitSuggestion('m', False,
                              f'Diagonal {asMetres} read as metres; read as '
                              f'millimetres it would be {asMillimetres}.')
    return UnitSuggestion('mm', False,
                          f'Diagonal {asMillimetres} read as millimetres; '
                          f'read as metres it would be {asMetres}.')


def suggest_unit(raw_diagonal: float,
                 beside: float | None = None) -> UnitSuggestion:
    """Guess the likely import unit from the raw bounding-box diagonal.

    Heuristic for typical engineering parts (their real size is ~0.01-10 m):
    interpret the raw number so the part lands in that band. e.g. a diagonal of
    500 is most likely millimetres (0.5 m); 0.5 is likely metres.

    *beside* is the diagonal of the model that is there already, in metres
    (DP-8385): a body then gets the unit that makes it a part of that model.

    The message names the diagonal the way it would read once imported with
    the suggested unit, with its unit and four significant figures, so the
    number is never a bare ``0.435697``.
    """
    d = abs(raw_diagonal)
    if d == 0:
        return UnitSuggestion('m', False, 'Degenerate geometry (zero size).')
    if beside:
        return _suggest_beside(d, d / abs(beside))
    if 1 < d <= 100:
        # DP-6125. A raw diagonal of 55 is a 55 m part read as metres and a
        # 55 mm part read as millimetres; the second is far the commoner
        # CFD model (a 50 mm sector came out as "metres, a plausible size").
        # Millimetres is proposed, and the user is asked to check. DP-8385:
        # 1 to 10 stays metres, and is as much a question.
        return _to_check(d, 'mm' if d > 10 else 'm')
    if 0.01 <= d <= 1:
        return UnitSuggestion('m', True,
                              f'Diagonal {_length_text(d)} read as metres: '
                              f'a plausible size.')
    if 100 < d <= 100_000:
        return UnitSuggestion('mm', True,
                              f'Diagonal {_length_text(d / 1000)} read as '
                              f'millimetres: a plausible size.')
    if d < 0.01:
        # DP-8385. Metres is the larger of the two: read as millimetres the
        # part would be a thousand times smaller still.
        return UnitSuggestion('m', False,
                              f'Diagonal {_length_text(d)} read as metres is '
                              f'very small: check the unit.')
    return UnitSuggestion('mm', False,
                          f'Diagonal {_length_text(d / 1000)} read as '
                          f'millimetres is very large: check the unit.')


def _suggest_beside(d: float, ratio: float) -> UnitSuggestion:
    """DP-8385. *ratio*: the body read as metres over the model there is.

    Up to three times the model, metres fits (millimetres would make it
    thousandths of the model); above, millimetres is nearer to its size.
    Between 3 and 100 times both are possible, so the user is asked.
    """
    if ratio < 1e-3:
        return UnitSuggestion('m', False,
                              f'Diagonal {_length_text(d)} read as metres is '
                              f'very small beside the model: check the unit.')
    if ratio <= 3:
        return UnitSuggestion('m', True,
                              f'Diagonal {_length_text(d)} read as metres: '
                              f'it fits the size of the model.')
    if ratio <= 100:
        return _to_check(d, 'mm')
    if ratio <= 3000:
        return UnitSuggestion('mm', True,
                              f'Diagonal {_length_text(d / 1000)} read as '
                              f'millimetres: it fits the size of the model.')
    return UnitSuggestion('mm', False,
                          f'Diagonal {_length_text(d / 1000)} read as '
                          f'millimetres is very large beside the model: '
                          f'check the unit.')


#: DP-9331. Formats that state their own length unit. Every other geometry
#: file is a set of bare numbers, and its unit has to be given by a person.
UNIT_IN_FILE = frozenset({'.step', '.stp', '.iges', '.igs', '.foamcad'})


def surface_bounds(path):
    """``(x0, x1, y0, y1, z0, z1)`` of an STL or OBJ file in its own numbers,
    or ``None`` where no size can be read."""
    from pathlib import Path

    from vtkmodules.vtkIOGeometry import vtkSTLReader

    from foammesh.core.geometry.importers.stl_importer import readable_stl

    suffix = Path(path).suffix.lower()
    if suffix not in ('.stl', '.obj'):
        return None
    try:
        if suffix == '.stl':
            reader = vtkSTLReader()
            with readable_stl(path) as readable:                   # DP-7431
                reader.SetFileName(str(readable))
                reader.Update()
            data = reader.GetOutput()
        else:
            from foammesh.core.geometry.importers.obj_importer import (
                obj_polydata)
            data = obj_polydata(path)                              # DP-9581
        if data is None or data.GetNumberOfPoints() == 0:
            return None
        box = tuple(float(value) for value in data.GetBounds())
        # DP-8864: a corner that is no number has no size to show.
        return box if all(map(math.isfinite, box)) else None
    except Exception:                                          # noqa: BLE001
        # A file the reader cannot open is the import's problem to report.
        return None


def unit_needed(path, beside: float | None = None):
    """DP-9331. ``(message, suggested unit or None)`` for an import of *path*
    that names no unit, or ``None`` when the file states its own. *beside* is
    the diagonal of the model already there, in metres."""
    from pathlib import Path

    name = Path(path).name
    if Path(path).suffix.lower() in UNIT_IN_FILE:
        return None
    message = (f"{name} carries no length unit: give 'unit', one of "
               f"{', '.join(UNIT_TO_M)}.")
    box = surface_bounds(path)
    if box is None:
        return message, None
    diagonal = math.dist(box[0::2], box[1::2])
    if not diagonal:
        return message, None
    suggestion = suggest_unit(diagonal, beside)
    return (f'{message} Suggested: {suggestion.unit}. {suggestion.message}',
            suggestion.unit)


def scale_warning(diagonal_m: float) -> str | None:
    """Return a warning if a *post-conversion* (SI) diagonal looks implausible."""
    if diagonal_m <= 0:
        return 'Geometry has zero/negative size.'
    if diagonal_m < 1e-3:
        return f'Geometry is very small ({diagonal_m:g} m) — check the import unit.'
    if diagonal_m > 1e4:
        return f'Geometry is very large ({diagonal_m:g} m) — check the import unit.'
    return None
