"""The spaces of the model that hold no region point, so get no cells.

DP-9186. snappyHexMesh meshes the space of each region point. Of a model with
several spaces only the largest had one, and nobody said that the others stay
empty. MEASURED: of a box with two chambers one was meshed, of two boxes that
overlap (DP-9417) and of two cubes that touch along an edge (DP-9427) one body
was, and the verdict was that of a complete mesh.

A solid that stands in the flow is no such space: the mesh ends at it all
round. A space is named where it, or one it is beside, reaches the outside of
the model, and nothing is said when that outside is meshed itself.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import numpy as np

from foammesh.core.quantities import count_text, place_text

logger = logging.getLogger(__name__)

#: A space of which less than this share of the walls borders the mesh stands
#: beside it. One that borders more of it may be the casing or a solid meant
#: to stay without cells: it is named at the run, not held against the mesh.
BESIDE = 0.2
#: The spaces a sentence names.
NAMED = 4
#: Of the largest meshed space: a smaller one is a gap between two parts.
SMALLEST = 0.01


def _borders(labels) -> dict:
    """``{(label, other): voxel faces}`` of a labelled domain."""
    size = int(labels.max()) + 1
    counts = np.zeros(size * size, np.int64)
    for axis in range(3):
        first = np.moveaxis(labels, axis, 0)[:-1]
        second = np.moveaxis(labels, axis, 0)[1:]
        differ = first != second
        counts += np.bincount(
            first[differ].astype(np.int64) * size + second[differ],
            minlength=size * size)
    counts = counts.reshape(size, size)
    counts = counts + counts.T
    return {(int(a), int(b)): int(counts[a, b])
            for a, b in zip(*np.nonzero(counts))}


def spaces(field, meshed) -> list:
    """``[(space, beside)]`` of the labelled *field*, the largest first: those
    without a region point, *meshed* being the labels of the ones that have
    one (or an exclude point). *beside*: see :data:`BESIDE`."""
    meshed = set(meshed)
    left = {space.id: space for space in field.enclosed
            if space.id not in meshed}
    outside = {space.id for space in field.outside}
    if not left or not meshed or outside & meshed:
        return []
    borders = _borders(field.labels)
    open_ = {a for a, b in borders if a in left and b in outside}
    # A model as large as the domain has no outside round it.
    for axis in range(3):
        ends = np.moveaxis(field.labels, axis, 0)[[0, -1]]
        open_ |= set(np.unique(ends).tolist()) & set(left)
    while more := {b for a, b in borders if a in open_ and b in left} - open_:
        open_ |= more
    # A point is put into a body inside another by a person, on purpose
    # (DP-8141): the program takes the larger space.
    beside = {}
    for a, b in borders:
        if a in meshed and b not in (0, *meshed):
            beside.setdefault(a, set()).add(b)
    round_it = {b for held in beside.values() if len(held) == 1 for b in held}
    found = []
    for label in open_ - round_it:
        walls = {b: count for (a, b), count in borders.items() if a == label}
        near = sum(count for b, count in walls.items() if b in meshed)
        found.append((left[label], near < BESIDE * max(
            1, sum(count for b, count in walls.items() if b))))
    return sorted(found, key=lambda row: (-row[0].volume, row[0].id))


def sentence(rows) -> str:
    """What is said of the *rows* ``{'where', 'place'}``. A row with a
    ``text`` of its own (`grid_cover`) is said as it is."""
    said = [str(row['text']) for row in rows if row.get('text')]
    if said:
        return ' '.join(filter(None, [*said, sentence(
            [row for row in rows if not row.get('text')])]))
    if not rows:
        return ''
    at = [f'{row["where"]} at {place_text(row["place"])}'
          for row in rows[:NAMED]]
    more = len(rows) - len(at)
    if len(rows) == 1:
        return (f'The space {at[0]} has no region point, so it gets no '
                'cells. To mesh it, add a region there on Regions.')
    return (f'{count_text(len(rows), "space")} have no region point, so they '
            f'get no cells: {"; ".join(at)}'
            + (f'; and {more} more' if more else '')
            + '. To mesh one, add a region there on Regions.')


# -- kept with the run ------------------------------------------------------- #

def _record(case_path) -> Path:
    return (Path(case_path) / 'foammesh' / 'quality'
            / 'spaces_left_out.json')


def keep(case_path, rows) -> None:
    """Keep the *rows* a run is started with, for the check of its mesh: a
    region point added later is not in it."""
    path = _record(case_path)
    try:
        if not rows:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows), encoding='utf-8')
    except OSError as error:
        logger.warning('the spaces left out were not kept: %s', error)


def of_run(case_path) -> list:
    """The rows :func:`keep` kept, or none."""
    try:
        rows = json.loads(_record(case_path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    return [row for row in rows if isinstance(row, dict) and (
        row.get('text') or row.get('where')
        and len(row.get('place') or ()) == 3)]
