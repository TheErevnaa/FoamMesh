"""Validation and costing for user-supplied size expressions.

A ``MathEval`` size field is the most expressive refinement Gmsh offers: one
expression in ``x``, ``y`` and ``z`` sets the element size everywhere. It is
also the easiest control in the pipeline to misuse. Measured on a pipe, a
plausible radial expression produced 302,379 cells in 98 seconds; a mistyped
exponent would ask for far more and Gmsh would try.

So an expression is accepted only if two things hold:

* every name in it is one this module allows, and
* the size it produces across the domain does not ask for an absurd mesh.

The second is the point. Rejecting unknown *names* stops typos and would-be
injection; rejecting an absurd *cost* stops the far commoner mistake of an
expression that parses perfectly and means something enormous.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import re

from foammesh.core.quantities import agreeing
from foammesh.support import resource_module

#: DP-8262. Gmsh's own rules, shared with the run and the step by step session.
_gmsh = resource_module.load('foammesh._expression_text',
                             'gmsh/expression_text.py')

#: Variables Gmsh binds when evaluating a size expression.
VARIABLES = frozenset({'x', 'y', 'z'})

#: Functions Gmsh's expression parser provides. Anything outside this is
#: rejected by name rather than discovered at mesh time.
#: DP-8262. atan2, fmod, hypot and pow were in here: Gmsh has none of them,
#: and ended on each.
FUNCTIONS = frozenset(_gmsh.FUNCTIONS)

#: Named constants the parser understands.
#:
#: Plan 31 CP-08 item 1. ``F`` used to be in here. It is not a constant: in
#: Gmsh's expression parser ``F3`` means "the value of field 3", so listing
#: ``F`` admitted a reference to a field this plan does not know about, under
#: a numbering the user never sees. A reference like that is refused by name
#: below instead of being smuggled in as a constant.
CONSTANTS = frozenset({'pi', 'e', 'Pi'})

#: A reference to another Gmsh field by its runtime tag.
_FIELD_REFERENCE = re.compile(r'^F[0-9]*$')

_NAME = re.compile(r'[A-Za-z_][A-Za-z_0-9]*')
_ALLOWED_CHARACTERS = re.compile(r'^[A-Za-z_0-9 .,+\-*/^()%<>=!&|?:]*$')

#: Samples per axis when costing an expression over the bounding box. 9^3 is
#: 729 evaluations: enough to catch a runaway, cheap enough to run on a
#: keystroke.
SAMPLES = 9

#: The longest formula taken.
MAX_LENGTH = 512

#: No fixed element cap (2026-10-01: a mesh may go beyond 150 M cells when
#: the RAM holds it): an expression is refused only when the mesh it asks
#: for needs more RAM than is free (``resource_budget.mesher_memory_refusal``,
#: the same rule as the global sizing). This only keeps a runaway estimate a
#: finite integer.
ESTIMATE_CEILING = 10 ** 15


class ExpressionError(ValueError):
    pass


@dataclass(frozen=True)
class ExpressionCost:
    """What an expression asks for across the domain."""

    minimum_size: float
    maximum_size: float
    estimated_elements: int
    sampled: int
    non_positive: int

    def to_dict(self) -> dict:
        return {
            'minimumSize': self.minimum_size,
            'maximumSize': self.maximum_size,
            'estimatedElements': self.estimated_elements,
            'sampled': self.sampled,
            'nonPositive': self.non_positive,
        }


def validate_syntax(expression: str) -> str:
    """Check an expression uses only names and characters Gmsh understands."""
    text = str(expression or '').strip()
    if not text:
        raise ExpressionError('a math_eval size field needs an expression')
    if len(text) > MAX_LENGTH:
        raise ExpressionError(
            f'the expression is {len(text)} characters; {MAX_LENGTH} is the limit')
    if not _ALLOWED_CHARACTERS.match(text):
        bad = sorted({item for item in text if not _ALLOWED_CHARACTERS.match(item)})
        raise ExpressionError(
            f'the expression contains characters Gmsh will not parse: '
            f'{" ".join(bad)}')
    names = set(_NAME.findall(text))
    # Field references first, so the message says what the name meant rather
    # than listing it among the typos.
    references = sorted(name for name in names if _FIELD_REFERENCE.match(name))
    if references:
        raise ExpressionError(
            f'the expression reads another size field ({", ".join(references)}); '
            'Gmsh numbers fields at mesh time and this plan cannot say which '
            'field that is, so write the size in x, y and z instead')
    unknown = sorted({
        name for name in names
        if name not in VARIABLES and name not in FUNCTIONS
        and name[:1].lower() + name[1:] not in FUNCTIONS
        and name not in CONSTANTS})
    if unknown:
        raise ExpressionError(
            f'unknown {agreeing(len(unknown), "name")} in the expression: '
            f'{", ".join(unknown)}. '
            f'Available: {", ".join(sorted(VARIABLES))} and '
            f'{", ".join(sorted(FUNCTIONS))}')
    if not (names & VARIABLES):
        raise ExpressionError(
            'the expression does not use x, y or z, so it is a constant size; '
            'use a box, ball or cylinder field instead')
    reason = _gmsh.refusal(text)
    if reason:
        raise ExpressionError(
            f'Gmsh cannot read the expression {text!r}: {reason}')
    return text


def _to_python(expression: str) -> str:
    """Rewrite Gmsh's expression syntax into Python for costing.

    Only used to *estimate* the mesh, never to produce it -- Gmsh evaluates
    the original string. Written from the tree Gmsh's rules give, as Gmsh
    takes ``-x^2`` for ``(-x)^2``.
    """
    def write(tree):
        kind = tree[0]
        if kind in ('number', 'name'):
            return repr(tree[1]) if kind == 'number' else tree[1]
        if kind == 'call':
            return f'{tree[1]}({", ".join(map(write, tree[2]))})'
        if kind == 'neg':
            return f'(-{write(tree[1])})'
        sign = {'^': '**'}.get(kind, kind)
        return f'({write(tree[1])} {sign} {write(tree[2])})'
    return write(_gmsh.read(expression))


def _stations(low: float, high: float, zone=None) -> list:
    """``(coordinate, share of the span)`` samples along one axis.

    Nine even samples, as always. Plan 58: a *zone* ``(from, to, reach)``,
    where a size pattern is finest and the distance over which its size
    doubles, adds samples across it and outward from it at twice the distance
    each time; a sample then stands for the stretch half way to its
    neighbours. A zone narrower than one even step is counted that way, and
    the growth around it is not taken for a step.
    """
    points = [low + (high - low) * i / (SAMPLES - 1) for i in range(SAMPLES)]
    if zone is not None and high > low:
        start, end, reach = zone
        points += [start + (end - start) * i / 4 for i in range(5)]
        away = max(reach / 2, (high - low) * 1e-5)
        while start - away > low or end + away < high:
            points += [start - away, end + away]
            away *= 2
        points = sorted({p for p in points if low <= p <= high})
        return [(p, ((points[i + 1] if i + 1 < len(points) else p)
                     - (points[i - 1] if i else p)) / 2 / (high - low))
                for i, p in enumerate(points)]
    return [(p, 1 / SAMPLES) for p in points]


def cost(expression: str, bbox, zone=None) -> ExpressionCost:
    """Sample the expression across the bounding box and size the result.

    ``bbox`` is any object exposing ``xmin``/``xmax`` and so on. *zone* is
    where a size pattern is finest: ``(from, to, distance in which the size
    doubles)`` or ``None`` for each axis.
    """
    text = validate_syntax(expression)
    if bbox is None:
        raise ExpressionError(
            'the expression cannot be costed without geometry bounds; prepare '
            'the geometry first')
    try:
        bounds = (float(bbox.xmin), float(bbox.xmax), float(bbox.ymin),
                  float(bbox.ymax), float(bbox.zmin), float(bbox.zmax))
    except (AttributeError, TypeError, ValueError) as error:
        raise ExpressionError(
            'the geometry has no usable bounding box') from error

    environment = {name: _gmsh.FUNCTIONS[name][1] for name in FUNCTIONS}
    environment.update(_gmsh.CONSTANTS)
    try:
        compiled = compile(_to_python(text), '<size>', 'eval')
    except (SyntaxError, ValueError) as error:
        raise ExpressionError(
            f'the expression could not be evaluated: {error}') from error

    smallest, largest, non_positive = math.inf, 0.0, 0
    # Element count is integrated over the domain rather than taken from the
    # smallest size: a size *field* varies, so assuming the finest size fills
    # the whole box overstates the mesh by orders of magnitude. Measured on a
    # pipe, that assumption predicted 57 million elements for an expression
    # that produces 302,379.
    density_sum = 0.0
    xmin, xmax, ymin, ymax, zmin, zmax = bounds
    zone = tuple(zone or (None, None, None))
    along = [_stations(*span, part) for span, part in zip(
        ((xmin, xmax), (ymin, ymax), (zmin, zmax)), zone)]
    for px, wx in along[0]:
        for py, wy in along[1]:
            for pz, wz in along[2]:
                point = {'x': px, 'y': py, 'z': pz}
                try:
                    value = float(eval(  # noqa: S307 - allowlisted names only
                        compiled, {'__builtins__': {}}, {**environment, **point}))
                except ZeroDivisionError:
                    non_positive += 1
                    continue
                except Exception as error:
                    raise ExpressionError(
                        f'the expression could not be evaluated at '
                        f'({point["x"]:.4g}, {point["y"]:.4g}, '
                        f'{point["z"]:.4g}): {error}') from error
                if not math.isfinite(value) or value <= 0:
                    non_positive += 1
                    continue
                smallest = min(smallest, value)
                largest = max(largest, value)
                density_sum += wx * wy * wz / (value ** 3)

    total = len(along[0]) * len(along[1]) * len(along[2])
    if non_positive == total:
        raise ExpressionError(
            'the expression produced no positive size anywhere in the domain; '
            'an element size must be greater than zero')
    if non_positive:
        # A size that goes non-positive somewhere is a mesh Gmsh cannot make.
        raise ExpressionError(
            f'the expression is zero, negative or undefined at {non_positive} '
            f'of {total} sampled points; an element size must be positive '
            'everywhere in the domain')

    box_volume = abs((xmax - xmin) * (ymax - ymin) * (zmax - zmin))
    # Roughly six tetrahedra fill a cube of edge h, so each sample contributes
    # its share of the box divided by h cubed.
    estimate = int(min(6.0 * box_volume * density_sum,
                       float(ESTIMATE_CEILING)))
    from foammesh.support.resource_budget import mesher_memory_refusal

    refusal = mesher_memory_refusal('gmsh', estimate)
    if refusal is not None:
        raise ExpressionError(
            f'the expression asks for roughly {estimate:,} elements '
            f'(sizes from {smallest:.6g} to {largest:.6g} m across a '
            f'{box_volume:.6g} m³ domain): {refusal}. Raise the smallest '
            'size it produces, or restrict it to a smaller region.')
    return ExpressionCost(
        minimum_size=smallest, maximum_size=largest,
        estimated_elements=estimate, sampled=total, non_positive=non_positive)
