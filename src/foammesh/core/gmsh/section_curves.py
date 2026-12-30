"""The boundary curves of a 2D section, and the names given to them.

DP-9114. A section's patches are its boundary curves. They were named only by
number, in the text of ``gmsh.dimensionality.edge_names``, and the numbers were
learned from a first run. The entity table of the model a person picks in has
the same numbers, so the curves can be listed and named before a run. What is
stored stays that text: everything here reads it or writes it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from .plan_derivation import parse_edge_names

FIELD_ID = 'gmsh.dimensionality.edge_names'
MODE_FIELD_ID = 'gmsh.dimensionality.mode'
SECTION_MODES = ('two_d', 'axisymmetric')


@dataclass(frozen=True)
class SectionCurve:
    """One boundary curve; the midpoint and the length are in metres."""

    tag: int
    name: str = ''
    midpoint: tuple | None = None
    length: float | None = None

    @property
    def patch(self) -> str:
        """What the curve is published as."""
        return self.name or f'edge_{self.tag}'

    def to_dict(self) -> dict:
        return {'tag': self.tag, 'name': self.name, 'patch': self.patch,
                'midpoint': (None if self.midpoint is None
                             else [float(v) for v in self.midpoint]),
                'length': self.length}


def is_section(mode) -> bool:
    return str(getattr(mode, 'value', mode) or '').split('.')[-1] \
        in SECTION_MODES


def names_by_tag(text) -> dict:
    """``{curve number: name}``; refused as ``parse_edge_names`` refuses."""
    return {tag: name for name, tags in parse_edge_names(text)
            for tag in tags}


def boundary_curves(rows: Iterable[dict], names: dict | None = None) -> list:
    """The boundary curves among the entity table's *rows*.

    A curve of exactly one surface, the rule the run takes its patches by
    (``record_boundary_surfaces``): one two surfaces share is inside.
    """
    names = names or {}
    found = []
    for row in rows:
        if int(row['dim']) != 1 or len(row.get('up') or ()) != 1:
            continue
        tag, midpoint = int(row['tag']), row.get('midpoint')
        found.append(SectionCurve(
            tag, names.get(tag, ''),
            None if midpoint is None else tuple(midpoint),
            row.get('length')))
    return sorted(found, key=lambda curve: curve.tag)


def missing(names: dict, curves: Iterable[SectionCurve]) -> list:
    """``[(name, number)]`` of the names that no boundary curve has."""
    there = {curve.tag for curve in curves}
    return [(name, tag) for tag, name in names.items() if tag not in there]


def missing_text(gone) -> str:
    """The sentence of the page on the names in *gone*, or ''."""
    if not gone:
        return ''
    said = ', '.join(f'{name}: {tag}' for name, tag in gone)
    return (f'Edge names: {said} is no boundary curve of this section, so '
            'the run gives that name to nothing. Name another curve, or '
            'take the number out.' if len(gone) == 1 else
            f'Edge names: {said} are no boundary curves of this section, so '
            'the run gives those names to nothing. Name other curves, or '
            'take the numbers out.')


def with_name(text, tags: Iterable[int], name: str) -> str:
    """*text* with the curves *tags* called *name*; '' takes their name away.

    The other entries keep their order and their numbers. A name the field
    does not take is refused in the field's own words.
    """
    name, chosen = str(name or '').strip(), [int(tag) for tag in tags]
    entries = {held: [tag for tag in numbers if tag not in chosen]
               for held, numbers in parse_edge_names(text)}
    if name:
        entries[name] = sorted({*entries.get(name, ()), *chosen})
    made = '; '.join(f'{held}: ' + ', '.join(map(str, numbers))
                     for held, numbers in entries.items() if numbers)
    parse_edge_names(made)
    return made


__all__ = ['FIELD_ID', 'MODE_FIELD_ID', 'SECTION_MODES', 'SectionCurve',
           'boundary_curves', 'is_section', 'missing', 'missing_text',
           'names_by_tag', 'with_name']
