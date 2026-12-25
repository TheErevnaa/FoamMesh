#!/usr/bin/env python3
"""The expressions Gmsh reads in a size field, read the way Gmsh does.

DP-8262. Gmsh 4.15.2 reads the text of a MathEval, Param or MathEvalAniso
field only when a mesher asks for a size, and there an expression it cannot
read ends the whole process (``terminate called after throwing ...
mathex::parseatom()``) in place of an error.  So the text is read here first,
by the same rules, and refused in words.

The rules are MEASURED against Gmsh 4.15.2, not taken from its manual:

* names ``x y z``, ``pi``, ``Pi``, ``e`` and ``F<number>``, the size of the
  field of that number, without brackets after it;
* a sign only at the start, after an opening bracket or after a comma;
* one ``^`` per base: ``2^3^2`` is not read, ``(2^3)^2`` is;
* a function's name in small letters, its first letter small or capital.

Shared by the application, the batch run and the step by step session.
Standard library only.
"""
from __future__ import annotations

import math
import re

VARIABLES = ('x', 'y', 'z')
CONSTANTS = {'pi': math.pi, 'Pi': math.pi, 'e': math.e}


class Ends(ValueError):
    """A value at a point that ends Gmsh, and why."""


def _factorial(value):
    if value < 0 or value > 170:
        raise Ends('it takes the factorial of a number below 0 or above 170')
    # Of the nearest whole number; measured, 1 of 1.5 and of no number.
    return math.factorial(math.floor(value + 0.5) if value > 1.5 else 1)


#: name -> (how many values it takes: 1, or None for one or more, function)
FUNCTIONS = {
    'abs': (1, abs), 'fabs': (1, abs),
    'acos': (1, math.acos), 'asin': (1, math.asin), 'atan': (1, math.atan),
    'atanh': (1, math.atanh), 'fac': (1, _factorial),
    'ceil': (1, math.ceil), 'floor': (1, math.floor),
    'trunc': (1, math.trunc),
    'round': (1, lambda v: math.trunc(v + 0.5)),
    'cos': (1, math.cos), 'sin': (1, math.sin), 'tan': (1, math.tan),
    'cosh': (1, math.cosh), 'sinh': (1, math.sinh), 'tanh': (1, math.tanh),
    'exp': (1, math.exp), 'log': (1, math.log), 'log10': (1, math.log10),
    'sqrt': (1, math.sqrt),
    'deg': (1, math.degrees), 'rad': (1, math.radians),
    'sign': (1, lambda v: -1 if v < 0 else 1),
    'step': (1, lambda v: 0 if v < 0 else 1),
    'max': (None, lambda *v: max(v)), 'min': (None, lambda *v: min(v)),
    # ``med`` is Gmsh's name for the mean
    'med': (None, lambda *v: sum(v) / len(v)),
    'sum': (None, lambda *v: sum(v)),
}

#: The options that hold an expression, by field type.
EXPRESSIONS = {
    'MathEval': ('F',),
    'Param': ('FX', 'FY', 'FZ'),
    'MathEvalAniso': ('M11', 'M12', 'M13', 'M22', 'M23', 'M33'),
}

_TOKEN = re.compile(
    r'\s*(?:(?P<number>(?:\d+\.?\d*|\.\d*)(?:[eE][+-]?\d*)?)'
    r'|(?P<name>[A-Za-z_][A-Za-z_0-9]*)|(?P<sign>\S))', re.ASCII)
_NUMBER = re.compile(r'([0-9.]*)([eE][+-]?[0-9]+)?')
_FIELD = re.compile(r'F(0|[1-9][0-9]*)$', re.ASCII)


class ExpressionError(ValueError):
    """An expression Gmsh cannot read, and why."""


def _number(text: str) -> float:
    """As Gmsh: ``.`` is 0, and ``1e+`` is 1."""
    digits, power = _NUMBER.match(text).groups('')
    return float((digits if digits != '.' else '0') + power)


def _tokens(text: str) -> list:
    out, at = [], 0
    text = text.rstrip(' \t\r\n')
    while at < len(text):
        found = _TOKEN.match(text, at)
        out.append((found.lastgroup, found.group(found.lastgroup)))
        at = found.end()
    return out


class _Reader:
    def __init__(self, text):
        self.tokens, self.at = _tokens(text), 0

    def peek(self):
        return (self.tokens[self.at] if self.at < len(self.tokens)
                else ('end', ''))

    def take(self, *signs):
        kind, text = self.peek()
        if kind == 'sign' and text in signs:
            self.at += 1
            return text
        return ''

    def read(self):
        if not self.tokens:
            raise ExpressionError('it is empty')
        tree = self.sum()
        if self.at < len(self.tokens):
            self.unexpected()
        return tree

    def unexpected(self):
        """What stands where an operator or the end should."""
        kind, text = self.peek()
        before = self.tokens[self.at - 1][1]
        if text == ')':
            raise ExpressionError('it has a ")" too many')
        if text == '^':
            raise ExpressionError(
                'it has two "^" in a row; write brackets, as in (a^b)^c')
        if text == ',':
            raise ExpressionError(
                'it has a comma outside a function; write a decimal number '
                'with a point')
        if text in ('<', '>', '=', '!', '&', '|', '?', ':'):
            raise ExpressionError(
                f'Gmsh has no {text!r}; step(v) is 1 where v is 0 or more '
                'and 0 where it is less')
        if kind == 'sign' and text != '(':
            raise ExpressionError(f'Gmsh does not know {text!r}')
        if text == '(' and _FIELD.match(before):
            raise ExpressionError(
                f'write {before} alone, without brackets after it')
        raise ExpressionError(
            f'an operator is missing between {before!r} and {text!r}')

    def sum(self):
        sign = self.take('+', '-')
        tree = self.product(sign)
        while True:
            op = self.take('+', '-')
            if not op:
                return tree
            tree = (op, tree, self.product())

    def product(self, sign=''):
        tree = self.power(sign)
        while True:
            op = self.take('*', '/', '%')
            if not op:
                return tree
            tree = (op, tree, self.power())

    def power(self, sign=''):
        tree = self.atom()
        if sign == '-':
            tree = ('neg', tree)
        if self.take('^'):
            tree = ('^', tree, self.atom())
        return tree

    def atom(self):
        kind, text = self.peek()
        self.at += 1
        if kind == 'end':
            raise ExpressionError('it ends too early')
        if kind == 'number':
            return ('number', _number(text))
        if kind == 'name':
            return self.named(text)
        if text == '(':
            if self.peek() == ('sign', ')'):
                raise ExpressionError('there is nothing between "(" and ")"')
            tree = self.sum()
            if not self.take(')'):
                self.close()
            return tree
        if text in ('+', '-'):
            raise ExpressionError(
                f'a {text!r} stands after another operator; write brackets, '
                'as in 2*(-x)')
        if text in ('*', '/', '^', '%', ',', ')'):
            raise ExpressionError(f'a value is missing before {text!r}')
        raise ExpressionError(f'Gmsh does not know {text!r}')

    def close(self):
        """An opened bracket that does not close where it should."""
        if self.peek()[0] == 'end':
            raise ExpressionError('a ")" is missing at the end')
        self.unexpected()

    def named(self, name):
        if name in VARIABLES or name in CONSTANTS:
            return ('name', name)
        field = _FIELD.match(name)
        if field:
            return ('field', int(field.group(1)))
        known = name[:1].lower() + name[1:]
        if known == 'rand':
            # DP-8876. MEASURED: Gmsh reads it, and never ends the edges.
            raise ExpressionError(
                f'{name} gives another size every time it is asked, and Gmsh '
                'would never finish the mesh. Write a size that depends on '
                'the place only')
        if known not in FUNCTIONS:
            raise ExpressionError(
                f'Gmsh does not know the name {name!r}. It knows x, y, z, '
                'pi, e, F and the number of a field, and the functions '
                + ', '.join(sorted(FUNCTIONS)))
        count = FUNCTIONS[known][0]
        if not self.take('('):
            raise ExpressionError(
                f'{name} needs its value in brackets, as in {name}(x)')
        values = []
        if not self.take(')'):
            values.append(self.sum())
            while self.take(','):
                values.append(self.sum())
            if count is not None and len(values) > count:
                raise ExpressionError(f'{name} takes one value')
            if not self.take(')'):
                self.close()
        if not values:
            raise ExpressionError(f'{name} needs a value in its brackets')
        return ('call', known, values)


def read(text):
    """The expression as a tree.  Raises :class:`ExpressionError`."""
    return _Reader(str(text or '')).read()


def refusal(text) -> str:
    """Why Gmsh cannot read *text*, or ``''``."""
    try:
        read(text)
    except ExpressionError as error:
        return str(error)
    return ''


def fields_read(tree) -> set:
    """The numbers of the fields the expression reads."""
    if tree[0] == 'field':
        return {tree[1]}
    if tree[0] == 'call':
        return set().union(*map(fields_read, tree[2])) if tree[2] else set()
    return set().union(*(fields_read(part) for part in tree[1:]
                         if isinstance(part, tuple)), set())


def value(tree, x, y, z):
    """The value at a point; NaN where it is not a number or reads a field.

    Raises :class:`Ends` where Gmsh would end, as on a division by zero.
    """
    kind = tree[0]
    if kind == 'number':
        return tree[1]
    if kind == 'name':
        return {'x': x, 'y': y, 'z': z}.get(tree[1], CONSTANTS.get(tree[1]))
    if kind == 'field':
        return math.nan
    values = [value(part, x, y, z)
              for part in (tree[2] if kind == 'call' else tree[1:])]
    if kind == '/' and values[1] == 0:
        raise Ends('it divides by zero')
    try:
        if kind == 'call':
            return float(FUNCTIONS[tree[1]][1](*values))
        if kind == 'neg':
            return -values[0]
        a, b = values
        if kind == '%':
            return math.fmod(a, b)
        if kind == '^':
            return math.pow(a, b)
        return {'+': a + b, '-': a - b, '*': a * b}[kind] if (
            kind != '/') else a / b
    except Ends:
        raise
    except (ValueError, OverflowError, ZeroDivisionError):
        return math.nan


# -- the fields of a project ------------------------------------------------- #

def _texts(node):
    """``(option, text)`` of the expressions of a field node."""
    wanted = EXPRESSIONS.get(node.get('type'), ())
    return [(option, str(text)) for option, text in node.get('strings') or ()
            if option in wanted]


def reads(nodes, node) -> list:
    """The names of the fields the expressions of *node* read, by ``F2``.

    The number is the field's place in the list, 1 for the first.  Gmsh's own
    numbers follow the order of building and were others at every rebuild of
    the step by step session, so they are put in only there
    (:func:`numbered`).
    """
    numbers = set()
    for _option, text in _texts(node):
        try:
            numbers |= fields_read(read(text))
        except ExpressionError:
            pass
    return [nodes[n - 1]['name'] for n in sorted(numbers)
            if 1 <= n <= len(nodes)]


def numbered(text: str, tags) -> str:
    """*text* with the place of each field read turned into its Gmsh number;
    *tags* are the numbers in the order of the list."""
    return re.sub(r'\bF([0-9]+)\b', lambda found: 'F%d' % tags[
        int(found.group(1)) - 1], text, flags=re.ASCII)


def check(nodes) -> None:
    """Refuse the first expression that would end or stall Gmsh.

    *nodes* are the rows as ``native_fields_v1.build`` takes them.
    """
    nodes = list(nodes)
    live = {node['name']: node for node in nodes if node.get('enabled', True)}
    for name, node in live.items():
        owner = f'size field {name!r}'
        for option, text in _texts(node):
            said = f'{owner}: Gmsh cannot read {option} = {text!r}: '
            try:
                tree = read(text)
            except ExpressionError as error:
                raise ExpressionError(f'{said}{error}') from None
            for number in sorted(fields_read(tree)):
                if not 1 <= number <= len(nodes):
                    raise ExpressionError(
                        f'{said}F{number} is the size of field {number} of '
                        f'the list, and the list has {len(nodes)}')
                if nodes[number - 1]['name'] not in live:
                    raise ExpressionError(
                        f'{said}F{number} is {nodes[number - 1]["name"]!r}, '
                        'which is switched off')
        again = _same_type_again(nodes, live, node)
        if again:
            raise ExpressionError(
                f'{owner} reads itself' if again == name else
                f'{owner} is a {node["type"]} field and its expression reads '
                f'another one, {again!r}. Gmsh never ends on that; write both '
                'in one expression, or combine them with a Min or Max field')


def _same_type_again(nodes, live, node) -> str:
    """The field of the same type that the expressions of *node* come to.

    MEASURED: Gmsh holds a lock of the type while it evaluates an expression,
    so an expression that comes to another one of its type, itself included,
    waits for ever.
    """
    ahead, seen = reads(nodes, node), set()
    while ahead:
        name = ahead.pop(0)
        if name in seen or name not in live:
            continue
        seen.add(name)
        other = live[name]
        if other['type'] == node['type']:
            return name
        ahead += [target for _option, target in other.get('refs') or ()]
        for _option, targets in other.get('refLists') or ():
            ahead += targets
        ahead += reads(nodes, other)
    return ''


def may_end(text: str) -> bool:
    """Whether Gmsh could end on a value of *text*: a division, a factorial."""
    return '/' in text or 'fac(' in text.lower()


def check_points(nodes, points) -> None:
    """Refuse an expression that has no value at one of *points*, where
    Gmsh asks for a size: a division by zero too ends the process."""
    for node in nodes:
        if not node.get('enabled', True):
            continue
        for option, text in _texts(node):
            tree = read(text)
            for x, y, z in points:
                try:
                    value(tree, x, y, z)
                except Ends as why:
                    raise ExpressionError(
                        f'size field {node["name"]!r}: Gmsh cannot use '
                        f'{option} = {text!r}: {why} at '
                        f'({x:.6g}, {y:.6g}, {z:.6g}), a point of the '
                        'geometry' + ('. Add a small number to the divisor'
                                      if 'divides' in str(why) else '')
                    ) from None
