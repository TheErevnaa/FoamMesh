#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""The project's display unit for lengths.

Plan 40 UXB3 (section 4.3.3). Storage stays SI: the case record and the
facade hold metres, always. This module only decides how a length is *shown*
and *typed*: ``m``, ``mm`` or ``in``. It defaults to the import unit of the
first geometry (Q4) and is ``m`` when nothing was imported. No Qt here.
"""
from __future__ import annotations

import math
import re
import weakref
from typing import Callable

#: Unit name -> metres per unit.
UNIT_METRES = {'m': 1.0, 'mm': 1.0e-3, 'in': 0.0254}
#: Import units that are not display units, and the nearest one that is.
_ALIASES = {'cm': 'mm', 'um': 'mm', 'µm': 'mm', 'ft': 'in', 'inch': 'in',
            'inches': 'in', 'meter': 'm', 'metre': 'm', 'meters': 'm',
            'metres': 'm', 'millimeter': 'mm', 'millimetre': 'mm'}
#: Significant figures a number shows with; full precision on focus.
SIGNIFICANT_FIGURES = 4

_state = {'unit': 'm', 'chosen': False, 'project': False}
_listeners: list = []


def _normal(unit) -> str | None:
    name = str(unit or '').strip().lower()
    name = _ALIASES.get(name, name)
    return name if name in UNIT_METRES else None


def current() -> str:
    """The unit lengths are shown in: ``m``, ``mm`` or ``in``."""
    return _state['unit']


def is_chosen() -> bool:
    """True once a unit was imported or chosen."""
    return bool(_state['chosen'])


def is_settled() -> bool:
    """True while a project is open: a readout then says its lengths in the
    project's unit, as the fields do, and does not pick one by their size.

    DP-8009. A project whose geometry says no unit, or that was drawn here,
    said its size in mm beside fields in m.
    """
    return bool(_state['chosen'] or _state['project'])


def metres_per_unit() -> float:
    return UNIT_METRES[_state['unit']]


def set_unit(unit) -> bool:
    """Choose the display unit. False when the name is not one of ours."""
    name = _normal(unit)
    if name is None:
        return False
    _state['chosen'] = True
    _apply(name)
    return True


def adopt_import_unit(unit) -> None:
    """Default to the first geometry's import unit, unless one was chosen."""
    if _state['chosen']:
        return
    name = _normal(unit)
    if name is not None:
        _state['chosen'] = True
        _apply(name)


def reset() -> None:
    """A new or reopened project starts again from ``m``."""
    _state['chosen'] = _state['project'] = False
    _apply('m')


#: What the listeners were told last: the unit, and whether it is a project's.
_told = ('m', False)


def _apply(name: str) -> None:
    """DP-8515. A project in m opened after one in mm: the unit was m from the
    close on, so nobody was told when it became the project's own, and what
    picks a unit by the size until then stayed in mm."""
    global _told
    _state['unit'] = name
    now = (name, is_settled())
    if now != _told:
        _told = now
        for ref in list(_listeners):
            callback = ref()
            if callback is None:
                _listeners.remove(ref)
            else:
                try:
                    callback()
                except RuntimeError as error:
                    # The owner is alive in Python but Qt already deleted its
                    # widget (a window closed with the unit still subscribed):
                    # forget it rather than fail the next project's reset.
                    if 'already deleted' not in str(error):
                        raise
                    _listeners.remove(ref)


def subscribe(callback: Callable[[], None]) -> None:
    """Call *callback* when the unit changes, or becomes that of a project
    (held weakly)."""
    # DP-6407. Dead references were dropped only when the unit changed, so
    # every closed page's editors left one behind (~24 a round in the live
    # soak); drop them whenever a new listener arrives.
    _listeners[:] = [held for held in _listeners if held() is not None]
    try:
        ref = weakref.WeakMethod(callback)
    except TypeError:
        ref = (lambda cb=callback: cb)
    _listeners.append(ref)


def to_display(metres: float) -> float:
    return float(metres) / metres_per_unit()


def from_display(value: float) -> float:
    return float(value) * metres_per_unit()


def typed_unit(scale) -> str:
    """What a number counts that stands for *scale* metres: ``mm`` for 0.001.

    DP-8121. The hand-written vertices of the background mesh are typed in the
    unit its Scale says, whatever the project's is.
    """
    try:
        metres = float(scale)
    except (TypeError, ValueError):
        metres = 0.0
    if not (math.isfinite(metres) and metres > 0):
        metres = 1.0                       # as the writer does
    for name, per in {**UNIT_METRES, 'cm': 1.0e-2, 'µm': 1.0e-6,
                      'ft': 0.3048}.items():
        if math.isclose(metres, per, rel_tol=1e-9):
            return name
    return f'× {metres:g} m'


def per_mm() -> float:
    """What a distance kept in mm, a deviation, is multiplied by to be shown
    in the project's unit (DP-8121)."""
    return UNIT_METRES['mm'] / metres_per_unit()


def power_unit(power: int) -> tuple:
    """``(factor, unit)``: a stored value that is a length to *power* times
    the factor is what the window shows: ``mm``, ``mm²``, ``mm³``; ``(1.0, '')``
    for power 0, a plain number."""
    power = int(power)
    if power == 0:
        return 1.0, ''
    return (1.0 / metres_per_unit() ** power,
            current() + {2: '²', 3: '³'}.get(power, ''))


def significant(value: float, figures: int = SIGNIFICANT_FIGURES) -> str:
    """*value* to *figures* significant figures, no exponent for plain sizes."""
    number = float(value)
    if number == 0:
        return '0'
    if 10 ** figures <= abs(number) < 1e7:
        # 20000, not 2e04; longer ones are wider than a coordinate box.
        return f'{number:.0f}'
    text = f'{number:.{figures}g}'
    if 'e' in text:
        return text.replace('e+', 'e')
    return text


#: More figures than anybody types; a length worked out has all sixteen.
TYPED_FIGURES = 10


def is_typed(value: float) -> bool:
    """Whether *value* ends within ten figures; one that does not
    (33.333333...) was worked out."""
    number = float(value)
    return math.isfinite(number) and abs(
        number - float(f'{number:.{TYPED_FIGURES}g}')) <= 1e-13 * abs(number)


def typed(value: float, figures: int = SIGNIFICANT_FIGURES) -> str:
    """A number of the person's own, whole: ``-5412345.5`` (DP-8373).

    One that does not end within ten figures (33.333333...) was worked out,
    and is given to *figures* significant figures like any other.
    """
    number = float(value)
    if not is_typed(number):
        return significant(number, figures)
    whole = float(f'{number:.{TYPED_FIGURES}g}')
    if whole == 0 or not 1e-4 <= abs(whole) < 1e12:
        return significant(whole, TYPED_FIGURES)
    places = max(0, TYPED_FIGURES - 1 - math.floor(math.log10(abs(whole))))
    text = f'{whole:.{places}f}'
    return text.rstrip('0').rstrip('.') if '.' in text else text


def typed_length(metres: float, *, unit: bool = True) -> str:
    """A length the person chose, in the project's unit and not rounded.

    For the lines and tables that repeat it; :func:`format_length` is for a
    length FoamMesh measured or worked out.
    """
    text = typed(to_display(metres))
    return f'{text} {current()}' if unit else text


def rounded(values, low, high) -> tuple:
    """DP-8478. *values* worked out from the bounds *low* to *high* (all in
    one unit) without the noise of single precision: ``50``, not
    ``50.000000745``.

    The surfaces on the screen are held in single precision, about seven
    figures of the largest coordinate. A small model far from the origin
    keeps a thousandth of its size.
    """
    ends = [abs(float(v)) for v in (*low, *high)]
    size, span = max(ends), max(abs(b - a) for a, b in zip(low, high))
    if not (math.isfinite(size) and size > 0):
        return tuple(float(v) for v in values)
    places = 6 - math.floor(math.log10(size))
    if span > 0:
        places = max(places, 3 - math.floor(math.log10(span)))
    return tuple(round(float(v), places) + 0.0 for v in values)


def proposed(values, low, high) -> tuple:
    """DP-8478. :func:`rounded` for lengths in metres, in the unit they are
    shown in. For what a form starts on; never for what a person typed."""
    def show(numbers):
        return [to_display(float(v)) for v in numbers]
    return tuple(from_display(v) for v in rounded(
        show(values), show(low), show(high)))


def proposed_centre(extent) -> tuple:
    """DP-8478. The middle of ``(xmin, xmax, ymin, ymax, zmin, zmax)``."""
    low, high = tuple(extent)[::2], tuple(extent)[1::2]
    return proposed([(a + b) / 2 for a, b in zip(low, high)], low, high)


def format_length(metres: float, *, unit: bool = True) -> str:
    """A length stored in metres as the project shows it: ``12.5 mm``."""
    text = significant(to_display(metres))
    return f'{text} {current()}' if unit else text


def short_length(metres: float, *, elsewhere: bool = False) -> str | None:
    """A size the program works out, to 3 figures in the project's unit.

    *elsewhere*: ``None`` with no project open, where the caller has a unit
    of its own to give it in.
    """
    if elsewhere and not is_settled():
        return None
    text = significant(to_display(metres), 3)
    if 'e' in text and abs(float(text)) >= 1.0:
        text = f'{float(text):.0f}'                 # 1500, not 1.5e03
    return f'{text} {current()}'


def format_volume(cubic_metres: float) -> str:
    """A volume in the project's length unit: ``0.0100 m³``, ``94,000 mm³``.

    DP-7602. The spaces of a project in mm were listed in m³.
    """
    value = float(cubic_metres)
    if current() == 'm':
        if value and abs(value) < 1e-4:
            return f'{value:.2e} m³'
        # DP-9110. Buildings were listed as 9490953706.3076 m³.
        if abs(value) >= 1e6:
            return f'{value:.3g} m³'
        return (f'{value:,.0f} m³' if abs(value) >= 1000
                else f'{value:.4f} m³')
    value /= metres_per_unit() ** 3
    text = f'{value:,.0f}' if abs(value) >= 100 else significant(value)
    return f'{text} {current()}³'


_NUMBER = r'-?(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)'
_LIST = rf'{_NUMBER}(?:, *{_NUMBER})+'
#: DP-8512. Lengths with the unit after the last of them: ``0.0068, 0.0021 m``.
#: A whole number before the comma may count something: ``surface 12, 0.5 m``.
_BROKEN = r'-?\d+(?:\.\d+(?:[eE][-+]?\d+)?|[eE][-+]?\d+)'
_ROW = rf'{_BROKEN}(?:, {_BROKEN})+(?:,? (?:and|or) {_BROKEN})?'
#: A length, an area or a volume of a sentence in metres: ``0.0061 m``,
#: ``0.2 to 0.5 m``, ``[0, 0.1, 0.2] metres``, ``0.004 m²``. Not ``10 m/s``,
#: nor the minutes of ``2 m 10 s`` or ``1 h 5 m``.
_IN_METRES = re.compile(
    rf'(?<![\w.,])(?<!\d h )(?<!\dh )(?P<what>[\[(]{_LIST}[\])]|{_ROW}|{_NUMBER}(?: (?:to|and) {_NUMBER})?)'
    r' ?(?:m(?P<power>[²³])?|metres)(?![\w/^·²³]|\.\w| \d+(?:\.\d+)? ?s\b)')


def in_text(text) -> str:
    """*text* with the lengths it gives in metres in the project's unit.

    DP-7926, DP-7953. What the core, a run and a refusal say is written once,
    in metres, and a run keeps its sentences with its record; the unit can be
    chosen later. So the window puts it right where the sentence is shown. A
    number keeps the figures it was written with.
    """
    text = str(text)
    if current() == 'm' or 'm' not in text:
        return text

    def shown(match):
        power = {'²': 2, '³': 3}.get(match['power'], 1)
        per = metres_per_unit() ** power

        def number(found):
            written = found.group()
            digits = re.sub(r'[eE].*|\D', '', written).lstrip('0')
            value = float(written.replace(',', '')) / per
            figures = max(SIGNIFICANT_FIGURES, min(len(digits), 9))
            if value == 0:
                return '0'
            if 1e-4 <= abs(value) < 1e9:
                places = max(0, figures - 1 - math.floor(math.log10(abs(value))))
                plain = f'{value:.{places}f}'
                return plain.rstrip('0').rstrip('.') if '.' in plain else plain
            return significant(value, figures)

        return (re.sub(_NUMBER, number, match['what'])
                + f' {current()}{match["power"] or ""}')

    return _IN_METRES.sub(shown, text)


#: ``in metres`` as the unit a number is typed in. Not ``the geometry is put in
#: metres``, which is so in every project, nor ``in square metres``.
_THE_UNIT = re.compile(r'(?<!put )(?<!already )\bin metres\b')


def in_words() -> str:
    """The project's unit as a word: ``metres``, ``millimetres``, ``inches``."""
    return {'m': 'metres', 'mm': 'millimetres', 'in': 'inches'}[current()]


def in_help(text) -> str:
    """The help of a setting with the unit its number is typed in.

    DP-8009. The catalogue says "in metres", which is what is stored and what
    a connected program sends. The box takes the project's unit, so 0.008 typed
    after the tooltip of a project in mm gave cells 1000 times too small. A
    help that speaks of millimetres too tells the one from the other (Scale)
    and stays as it is.
    """
    text = str(text)
    if current() == 'm' or 'millimet' in text:
        return text
    return _THE_UNIT.sub('in ' + in_words(), in_text(text))


def gives_metres(text) -> bool:
    """Whether *text* says something else once the unit is not metres."""
    text = str(text or '')
    return bool('m' in text
                and (_THE_UNIT.search(text) or _IN_METRES.search(text)))


def unit_of(entries) -> str | None:
    """The unit the first of the store's *entries* came in that says one."""
    for entry in entries:
        # FIX-K (WALK-2): a surface import (STL, OBJ) records the unit the
        # file was written in as 'source_unit' and has no 'declared_unit' or
        # 'unit', so such a case reopened in metres however it was left.
        name = _normal(entry.get('declared_unit') or entry.get('source_unit')
                       or entry.get('unit'))
        if name is not None:
            return name
    return None


def adopt_from_case(case_path) -> None:
    """A case opened from disk: start from the unit its first geometry came in."""
    _state['chosen'], _state['project'] = False, True
    _state['unit'] = 'm'
    adopt_from_store(case_path)
    _apply(_state['unit'])


def adopt_from_store(case_path) -> None:
    """Default to the unit the case's first geometry came in, unless chosen.

    DP-7721. Asked of the stored geometry after an import too: a STEP file
    says its own unit, and the import dialog's answer for it is only ``m``.
    """
    if is_chosen():
        return
    try:
        from foammesh.core.geometry.store import GeometryArtifactStore
        adopt_import_unit(GeometryArtifactStore(case_path).project_unit())
    except Exception:                                       # noqa: BLE001
        # No manifest, or one this build cannot read: the display stays in m.
        pass
