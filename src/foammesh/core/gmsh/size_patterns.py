"""Plan 58: standard size patterns, written out as one Gmsh formula each.

Gmsh's ``MathEval`` field takes any size as a formula in x, y and z. The sizes
people want near a body are a few shapes, so each is a field type of its own:
the user fills in numbers and this module writes the formula. The run, the
check and the cost are those of a typed formula (``size_fields`` hands the
text to ``_expression_field``), and *Copy to an own formula* stores the very
same text.

Every pattern but the ramp is ``min(largest, smallest + slope * distance)``:
the smallest size in a fine zone, growing away from it by the growth ratio g
(each element g times the one before, so the size gains ``g - 1`` per unit of
distance), up to the largest size.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

AXES = ('x', 'y', 'z')


class SizePatternError(ValueError):
    pass


#: The patterns, in the order the list offers them, each with the row
#: parameters it reads. Read by ``core.gmsh.fields`` for the form and checked
#: against the formulas by ``tests/unit/test_plan58_gmsh_size_patterns.py``.
PATTERN_PARAMETERS = {
    'around_body': frozenset({
        'boxMin', 'boxMax', 'sizeInside', 'sizeOutside',
        'growthMin', 'growthMax'}),
    'body_wake': frozenset({
        'boxMin', 'boxMax', 'direction', 'sizeInside', 'sizeOutside',
        'growthBefore', 'growthAfter', 'growth', 'wakeWidening'}),
    'axis_band': frozenset({
        'bandAxis', 'bandFrom', 'bandTo', 'sizeInside', 'sizeOutside',
        'growthBefore', 'growthAfter'}),
    'near_plane': frozenset({
        'centre', 'direction', 'planeHeight', 'sizeInside', 'sizeOutside',
        'growth'}),
    'around_point': frozenset({
        'centre', 'radius', 'sizeInside', 'sizeOutside', 'growth'}),
    'around_line': frozenset({
        'centre', 'direction', 'radius', 'sizeInside', 'sizeOutside',
        'growth'}),
    'axis_ramp': frozenset({
        'bandAxis', 'bandFrom', 'bandTo', 'sizeStart', 'sizeEnd'}),
}

PATTERN_KINDS = frozenset(PATTERN_PARAMETERS)


@dataclass(frozen=True)
class Pattern:
    """One pattern's formula and where its small elements are."""

    expression: str
    #: ``((low, high, reach) | None, ...)`` for x, y and z: the extent the
    #: smallest size holds over and the distance in which it then doubles,
    #: which the cost has to sample however small they are.
    zone: tuple = (None, None, None)


# -- writing numbers and terms ------------------------------------------------ #

def _n(value) -> str:
    """*value* as text Gmsh reads: eight digits are far below any element,
    and keep a wake at an angle inside the 512 characters a formula may have."""
    number = float(value)
    if not math.isfinite(number):
        raise SizePatternError('a value is not a finite number')
    text = '%.8g' % number
    return '0' if text in ('-0', '0') else text


def _minus(name: str, value) -> str:
    """``x-1.5`` / ``x+1.5`` / ``x``."""
    number = float(value)
    if _n(number) == '0':
        return name
    return f'{name}-{_n(number)}' if number > 0 else f'{name}+{_n(-number)}'


def _linear(vector, offset) -> str:
    """``u . p - offset`` with the zero components left out."""
    text = ''
    for name, weight in zip(AXES, vector):
        if abs(weight) < 1e-9:
            continue
        size = '' if abs(abs(weight) - 1) < 1e-9 else f'{_n(abs(weight))}*'
        sign = '-' if weight < 0 else ('+' if text else '')
        text += f'{sign}{size}{name}'
    return _minus(text, offset)


def _greatest(*terms) -> str:
    text = terms[0]
    for term in terms[1:]:
        text = f'max({text},{term})'
    return text


def _capped(inside, outside, distance_term: str) -> str:
    return f'min({_n(outside)},{_n(inside)}+{distance_term})'


# -- the two spellings of a row ------------------------------------------------- #

def stored_row(values) -> dict:
    """``box_min.x`` (the form, the local API) -> ``boxMin: {x: ..}``."""
    row: dict = {}
    for key, value in dict(values or {}).items():
        name, _, part = str(key).partition('.')
        first, *rest = name.split('_')
        name = first + ''.join(word[:1].upper() + word[1:] for word in rest)
        if part:
            row.setdefault(name, {})[part] = value
        else:
            row[name] = value
    return row


def editor_row(row) -> dict:
    """The way back: ``boxMin: {x: ..}`` -> ``box_min.x``."""
    values: dict = {}
    for name, value in dict(row or {}).items():
        key = ''.join(f'_{letter.lower()}' if letter.isupper() else letter
                      for letter in str(name))
        if isinstance(value, dict):
            values.update({f'{key}.{part}': item
                           for part, item in value.items()})
        else:
            values[key] = value
    return values


# -- reading a row ------------------------------------------------------------- #

def _plain(value):
    return getattr(value, 'value', value)


def _number(row, key: str, title: str, *, above=None, default=None) -> float:
    value = _plain(row.get(key))
    if value in (None, ''):
        value = default
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise SizePatternError(f'{title} is not set') from error
    if not math.isfinite(number):
        raise SizePatternError(f'{title} is not a finite number')
    if above is not None and number <= above:
        raise SizePatternError(f'{title} must be greater than {above:g}')
    return number


def _vector(row, key: str, default=0.0) -> tuple:
    value = row.get(key)
    if isinstance(value, dict):
        value = [value.get(axis, default) for axis in AXES]
    if value is None:
        value = (default,) * 3
    try:
        found = tuple(float(_plain(item)) for item in value)
    except (TypeError, ValueError) as error:
        raise SizePatternError(f'{key} needs three numbers') from error
    if len(found) != 3 or not all(math.isfinite(item) for item in found):
        raise SizePatternError(f'{key} needs three finite numbers')
    return found


def _sizes(row) -> tuple:
    inside = _number(row, 'sizeInside', 'the smallest size', above=0)
    outside = _number(row, 'sizeOutside', 'the largest size', above=0)
    if outside <= inside:
        raise SizePatternError(
            'the largest size must be greater than the smallest size')
    return inside, outside


def _slope(row, key: str, title='the growth') -> str:
    return _n(_number(row, key, title, above=1, default=1.2) - 1)


def _box(row) -> tuple:
    low, high = _vector(row, 'boxMin'), _vector(row, 'boxMax')
    if not all(b > a for a, b in zip(low, high)):
        raise SizePatternError(
            'the maximum corner must be greater than the minimum corner in '
            'x, y and z')
    return low, high


def _unit(row, what='the direction') -> tuple:
    vector = _vector(row, 'direction')
    length = math.sqrt(sum(item * item for item in vector))
    if length < 1e-12:
        raise SizePatternError(f'{what} cannot be 0, 0, 0')
    return tuple(item / length for item in vector)


def _dot(a, b) -> float:
    return sum(x * y for x, y in zip(a, b))


def _frame(u) -> tuple:
    """Two unit vectors square to *u*, the coordinate axes when *u* is one."""
    order = sorted(range(3), key=lambda i: (round(abs(u[i]), 9), i))
    seed = [0.0, 0.0, 0.0]
    seed[order[0]] = 1.0
    along = _dot(seed, u)
    v = [s - along * c for s, c in zip(seed, u)]
    length = math.sqrt(_dot(v, v))
    v = tuple(item / length for item in v)
    w = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2],
         u[0] * v[1] - u[1] * v[0])
    return v, w


def _band(row) -> tuple:
    axis = str(_plain(row.get('bandAxis')) or 'x').split('.')[-1].lower()
    if axis not in AXES:
        raise SizePatternError('the axis is x, y or z')
    start = _number(row, 'bandFrom', 'From', default=0)
    end = _number(row, 'bandTo', 'To', default=0)
    if end <= start:
        raise SizePatternError('To must be greater than From')
    return axis, start, end


def _zone(inside, growth, pairs) -> tuple:
    reach = inside / (growth - 1)
    return tuple(None if pair is None else (*pair, reach) for pair in pairs)


# -- the seven ------------------------------------------------------------------ #

def _around_body(row) -> Pattern:
    low, high = _box(row)
    inside, outside = _sizes(row)
    before = row.get('growthMin') or {}
    after = row.get('growthMax') or {}
    terms = ['0']
    fastest = 1.0
    for index, axis in enumerate(AXES):
        for side, source in (('-', before), ('+', after)):
            growth = _vector({'g': source}, 'g', 1.2)[index]
            if growth <= 1:
                raise SizePatternError(
                    f'the growth toward {side}{axis.upper()} must be greater '
                    'than 1')
            fastest = max(fastest, growth)
            distance = (f'({_n(low[index])}-{axis})' if side == '-' else
                        f'({_minus(axis, high[index])})')
            terms.append(f'{_n(growth - 1)}*{distance}')
    return Pattern(_capped(inside, outside, _greatest(*terms)),
                   _zone(inside, fastest, zip(low, high)))


def _body_wake(row) -> Pattern:
    low, high = _box(row)
    inside, outside = _sizes(row)
    u = _unit(row, 'the flow direction')
    centre = tuple((a + b) / 2 for a, b in zip(low, high))
    half = tuple((b - a) / 2 for a, b in zip(low, high))
    widening = _number(row, 'wakeWidening', 'the widening', default=0)
    if widening < 0:
        raise SizePatternError('the widening cannot be below 0')

    def reach(direction):
        return sum(abs(d) * h for d, h in zip(direction, half))

    middle = _dot(u, centre)
    behind = f'max(0,{_linear(u, middle + reach(u))})'
    terms = ['0']
    ahead = _linear([-item for item in u], -middle + reach(u))
    terms.append(
        f"{_slope(row, 'growthBefore', 'the growth ahead')}*({ahead})")
    side = _slope(row, 'growth', 'the growth to the sides')
    widens = f'-{_n(widening)}*{behind}' if widening else ''
    for direction in _frame(u):
        offset = _dot(direction, centre)
        terms.append(
            f'{side}*(abs({_linear(direction, offset)})'
            f'-{_n(reach(direction))}{widens})')
    along = _slope(row, 'growthAfter', 'the growth in the wake')
    return Pattern(
        _capped(inside, outside, f'{along}*{behind}+{_greatest(*terms)}'),
        _zone(inside, _number(row, 'growth', 'the growth', default=1.2),
              zip(low, high)))


def _axis_band(row) -> Pattern:
    axis, start, end = _band(row)
    inside, outside = _sizes(row)
    zone = tuple((start, end) if name == axis else None for name in AXES)
    growth = max(_number(row, key, 'the growth', default=1.2)
                 for key in ('growthBefore', 'growthAfter'))
    return Pattern(_capped(inside, outside, _greatest(
        '0',
        f"{_slope(row, 'growthBefore', 'the growth before')}"
        f'*({_n(start)}-{axis})',
        f"{_slope(row, 'growthAfter', 'the growth after')}"
        f'*({_minus(axis, end)})')),
        _zone(inside, max(growth, 1.0001), zone))


def _aligned(u):
    """The index of the axis *u* runs along, or ``None``."""
    for index, value in enumerate(u):
        if abs(abs(value) - 1) < 1e-9:
            return index
    return None


def _near_plane(row) -> Pattern:
    point = _vector(row, 'centre')
    u = _unit(row)
    height = _number(row, 'planeHeight', 'the height', default=0)
    if height < 0:
        raise SizePatternError('the height cannot be below 0')
    inside, outside = _sizes(row)
    # Signed, so +Z and -Z are one plane: the first component is positive.
    if next(item for item in u if abs(item) > 1e-9) < 0:
        u = tuple(-item for item in u)
    away = f'abs({_linear(u, _dot(u, point))})'
    distance = f'max(0,{away}-{_n(height)})' if height else away
    index = _aligned(u)
    zone = [None, None, None]
    if index is not None:
        zone[index] = (point[index] - height, point[index] + height)
    return Pattern(_capped(
        inside, outside, f"{_slope(row, 'growth')}*{distance}"),
        _zone(inside, _number(row, 'growth', 'the growth', default=1.2), zone))


def _around_point(row) -> Pattern:
    point = _vector(row, 'centre')
    radius = _number(row, 'radius', 'the radius', above=0)
    inside, outside = _sizes(row)
    squares = '+'.join(
        f'({_minus(axis, value)})^2' for axis, value in zip(AXES, point))
    return Pattern(
        _capped(inside, outside,
                f"{_slope(row, 'growth')}*max(0,sqrt({squares})-{_n(radius)})"),
        _zone(inside, _number(row, 'growth', 'the growth', default=1.2),
              ((value - radius, value + radius) for value in point)))


def _around_line(row) -> Pattern:
    point = _vector(row, 'centre')
    u = _unit(row)
    radius = _number(row, 'radius', 'the radius', above=0)
    inside, outside = _sizes(row)
    squares = '+'.join(
        f'({_linear(direction, _dot(direction, point))})^2'
        for direction in _frame(u))
    along = _aligned(u)
    zone = tuple(None if along is None or index == along
                 else (point[index] - radius, point[index] + radius)
                 for index in range(3))
    return Pattern(
        _capped(inside, outside,
                f"{_slope(row, 'growth')}*max(0,sqrt({squares})-{_n(radius)})"),
        _zone(inside, _number(row, 'growth', 'the growth', default=1.2), zone))


def _axis_ramp(row) -> Pattern:
    axis, start, end = _band(row)
    first = _number(row, 'sizeStart', 'the size at From', above=0)
    last = _number(row, 'sizeEnd', 'the size at To', above=0)
    if first == last:
        raise SizePatternError(
            'the size at From and the size at To are the same, so nothing '
            'changes along the axis')
    change = last - first
    step = f'{_n(abs(change))}*min(1,max(0,({_minus(axis, start)})/' \
           f'{_n(end - start)}))'
    return Pattern(f"{_n(first)}{'+' if change > 0 else '-'}{step}")


_WRITERS = {
    'around_body': _around_body, 'body_wake': _body_wake,
    'axis_band': _axis_band, 'near_plane': _near_plane,
    'around_point': _around_point, 'around_line': _around_line,
    'axis_ramp': _axis_ramp,
}


def compile_pattern(kind: str, row) -> Pattern:
    """The formula *row* means as a *kind*, or :class:`SizePatternError`."""
    try:
        writer = _WRITERS[str(kind)]
    except KeyError as error:
        raise SizePatternError(f'unknown size pattern {kind!r}') from error
    return writer(dict(row or {}))


# -- Fit to geometry ------------------------------------------------------------- #

def fitted(kind: str, bounds, row=None) -> dict:
    """The row values that place *kind* on *bounds* (xmin, xmax, ymin ...).

    Only the place: the sizes and the growth are the user's. *row* gives the
    direction and the axis already chosen, which the fit keeps.
    """
    row = dict(row or {})
    values = [float(item) for item in bounds]
    low, high = tuple(values[0::2]), tuple(values[1::2])
    centre = tuple((a + b) / 2 for a, b in zip(low, high))
    span = tuple(b - a for a, b in zip(low, high))
    largest = max(span)

    def vector(items):
        return {axis: float(value) for axis, value in zip(AXES, items)}

    if kind in ('around_body', 'body_wake'):
        # A flat thing has no thickness to put a box on; a hundredth of its
        # size makes it one.
        pad = [0.0 if item > 0 else largest / 100 for item in span]
        return {'boxMin': vector(a - p for a, p in zip(low, pad)),
                'boxMax': vector(b + p for b, p in zip(high, pad))}
    if kind in ('axis_band', 'axis_ramp'):
        axis = str(_plain(row.get('bandAxis')) or 'x').split('.')[-1].lower()
        index = AXES.index(axis) if axis in AXES else 0
        return {'bandFrom': low[index], 'bandTo': high[index]}
    if kind == 'near_plane':
        # The flat side: a picked flat boundary gives its own plane, a body
        # gives the side the direction points away from (its underside for Z).
        index = min(range(3), key=lambda i: span[i])
        if largest > 0 and span[index] <= 1e-6 * largest:
            point = list(centre)
            return {'centre': vector(point),
                    'direction': vector(1.0 if i == index else 0.0
                                        for i in range(3))}
        try:
            u = _unit(row)
        except SizePatternError:
            u = (0.0, 0.0, 1.0)
        return {'centre': vector(a if c > 1e-9 else (b if c < -1e-9 else m)
                                 for a, b, m, c in zip(low, high, centre, u))}
    if kind == 'around_point':
        return {'centre': vector(centre), 'radius': largest / 2}
    if kind == 'around_line':
        index = max(range(3), key=lambda i: span[i])
        across = max(span[i] for i in range(3) if i != index)
        return {'centre': vector(centre),
                'direction': vector(1.0 if i == index else 0.0
                                    for i in range(3)),
                'radius': (across or largest) / 2}
    raise SizePatternError(f'unknown size pattern {kind!r}')
