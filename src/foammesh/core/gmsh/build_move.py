"""What Build solid made goes along when the whole model is moved (DP-9505).

The steps of Build solid are in the op log of the Gmsh session and are made
again, on the imported geometry, by every run. A move of the whole model
changed the imported files alone: the solid built beside them stayed where it
was and was meshed there. The move is now one more step of the build, and Undo
takes that step out again.
"""
from __future__ import annotations

import json

import numpy as np

from .session import read_op_log, session_log_path

#: What is said when it could not go along.
STAYED = ('What Build solid made did not move with the model: {}. Remove those '
          'steps and build them again where the model is now.')
ON_THE_IMPORT = 'one of its steps cuts or changes the imported geometry'
NOT_EVEN = ('the Built-in geometry kernel cannot mirror it or scale it by '
            'different factors')


def _original(entry) -> bool:
    return entry.get('op') == 'session.build' and 'again' not in entry


def _matrix_of(entry):
    given = entry.get('kwargs') or {}
    if (entry.get('args') or [''])[0] != 'affine_transform' \
            or not given.get('built'):
        return None
    return np.array([float(one) for one in given['matrix'].split(',')]
                    ).reshape(4, 4)


def _same(one, other) -> bool:
    return one is not None and np.allclose(
        one, other, rtol=1e-9, atol=1e-12 * max(1., np.abs(other).max()))


def _write(case_path, entries) -> None:
    from foammesh.support.utils import replace_retrying

    path = session_log_path(case_path)
    scratch = path.with_name(path.name + '.tmp')
    scratch.write_text(''.join(
        json.dumps(entry, separators=(',', ':')) + '\n' for entry in entries),
        encoding='utf-8')
    replace_retrying(scratch, path)


def _stays(case_path, entries, matrix) -> str:
    """Why the build cannot be moved, or ``''``."""
    from .execution import build_stands_alone

    own = [entry.get('own') for entry in entries]
    if not (all(own) or None in own and build_stands_alone(case_path)):
        return ON_THE_IMPORT
    linear = matrix[:3, :3]
    square = linear @ linear.T
    if any((entry.get('kwargs') or {}).get('kernel') == 'geo'
           for entry in entries) and (np.linalg.det(linear) <= 0
                                      or not np.allclose(
                                          square, np.eye(3) * square[0, 0],
                                          rtol=0, atol=1e-9 * square[0, 0])):
        return NOT_EVEN
    return ''


def _bounds(entry, matrix):
    held = entry.get('bounds')
    if not held or len(held) != 6:
        return None
    corners = np.array([[held[i], held[2 + j], held[4 + k]]
                        for i in (0, 1) for j in (0, 1) for k in (0, 1)])
    corners = corners @ matrix[:3, :3].T + matrix[:3, 3]
    return [float(value) for pair in zip(corners.min(0), corners.max(0))
            for value in pair]


def carry(case_path, matrix, *, back: bool = False) -> tuple[bool, str]:
    """Move what Build solid made by the 4 x 4 *matrix*.

    Answers whether it moved, and what to tell the person when it did not.
    *back*: this undoes a move, and does nothing where the step it added is
    not there any more.
    """
    matrix = np.asarray(matrix, float)
    entries = read_op_log(case_path)
    steps = [at for at, entry in enumerate(entries) if _original(entry)]
    if not any((entries[at].get('args') or [''])[0] != 'parameter'
               for at in steps):
        return False, ''
    inverse = np.linalg.inv(matrix)
    if back:
        moves = [_matrix_of(entries[at]) for at in steps]
        if sum(_same(one, inverse) for one in moves) <= sum(
                _same(one, matrix) for one in moves):
            return False, ''
        if _same(moves[-1], inverse):
            # The last step of the build is the move that is undone.
            last = len(steps) - 1
            _write(case_path, [
                entry for at, entry in enumerate(entries)
                if at != steps[-1] and not (
                    entry.get('op') == 'session.build'
                    and entry.get('again') == last)])
            return True, ''
    held = [entries[at] for at in steps]
    why = _stays(case_path, held, matrix)
    if why:
        return False, STAYED.format(why)
    given = {'entities': [], 'matrix': ', '.join(
        repr(float(value)) for value in matrix.reshape(-1)), 'built': True}
    if (held[-1].get('kwargs') or {}).get('kernel') == 'geo':
        given['kernel'] = 'geo'
    step = {'op': 'session.build', 'args': ['affine_transform'],
            'kwargs': given, 'own': True}
    bounds = _bounds(next(entry for entry in reversed(entries)
                          if entry.get('op') == 'session.build'), matrix)
    if bounds is not None:
        step['bounds'] = bounds
    _write(case_path, [*entries, step])
    return True, ''


def text(case_path) -> str | None:
    """The op log as it is, for :func:`put_back`."""
    try:
        return session_log_path(case_path).read_text(encoding='utf-8')
    except OSError:
        return None


def put_back(case_path, held: str | None) -> None:
    if held is not None and text(case_path) != held:
        session_log_path(case_path).write_text(held, encoding='utf-8')


def tell(case_session) -> None:
    """The model Gmsh holds, and the list of steps, are made anew."""
    from .session_generate import registered_controller

    controller = registered_controller(case_session)
    if controller is not None:
        controller.build_moved()
