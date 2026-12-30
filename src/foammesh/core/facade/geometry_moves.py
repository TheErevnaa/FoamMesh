#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""``geometry.transform``: what is moved, and what of the case goes with it.

:class:`Move` reads the case once and answers, for a transform of one file, of
single bodies or of the whole model:

* which surfaces of which files move (DP-6998), refusing a body that is
  joined to surfaces that stay;
* which stored places move with them (DP-6997): region seeds, the points
  inside zones, excluded points, and (DP-7545) the shapes, the outer domain
  and the typed sizes of :mod:`foammesh.core.geometry.tied`;
* what the case then says: those places, the copies of the surfaces the
  window draws, the shift or the axis of a pair whose two sides have both
  moved, and whether a conformal pair still lies on one surface;
* what the person is told: what could not follow, or only in part
  (:meth:`Move.notes`).

The same :func:`follow` puts them back when a geometry revision is restored.
"""
from __future__ import annotations

import numpy as np

from foammesh.core.geometry import moves, tied
from foammesh.core.geometry.store import GeometryArtifactStore
from foammesh.db import surface_intent as model
from foammesh.db.configurations_schema import GeometryType, Shape

from .errors import PreconditionFailedError, ValidationFailedError


def _text(value) -> str:
    return str(getattr(value, 'value', value) or '')


def domain_round(held):
    """``(low, high) -> (low, high)``, for :class:`Move`: the box the case
    *held* meshes round a model of that size, or ``None``."""
    def domain(low, high):
        from foammesh.core.mesh.domain_box import domain_box
        box = domain_box(held, geometry_bounds=[
            end for ends in zip(low, high) for end in ends])
        return box and (box.bounds[0::2], box.bounds[1::2])
    return domain


class Move:
    """One transform of one case, planned before anything is written.

    Exactly one of *geometry_id* (a file), *rows* (the keys of geometry rows:
    a volume stands for itself and its surfaces) and *whole_model*.
    """

    def __init__(self, document, entries, operations, *, geometry_id=None,
                 rows=None, whole_model=False, domain=None):
        self.document = document
        self.whole = bool(whole_model)
        #: ``(low, high) -> (low, high)``: the box the mesh fills around a
        #: model of that size, or ``None``.
        self._domain = domain
        #: What :meth:`places` found, for :meth:`notes`.
        self._everything = False
        self._stayed, self._went, self._parts = [], set(), []
        self.entries = {str(entry['geometry_id']): entry for entry in entries}
        self.operations = operations
        self.matrix = GeometryArtifactStore.transform_stack(
            operations).matrix()
        self.surfaces = {str(key): row for key, row
                         in (document.get('geometry') or {}).items()
                         if _text(row.get('gType')) == GeometryType.SURFACE.value
                         and _text(row.get('shape')) ==
                         Shape.TRI_SURFACE_MESH.value}
        self._read = {}
        self._file_of_row = self._files()
        if sum((geometry_id is not None, rows is not None,
                bool(whole_model))) != 1:
            raise ValidationFailedError(
                'name what to move: geometry_id (one file), rows (geometry '
                'rows) or whole_model')
        self._bodies = []
        #: DP-8857. The rows that were named as surfaces of a body.
        self._faces = []
        if rows is not None:
            # In the order of the files, whichever process asks (DP-8184).
            chosen = self._chosen(rows)
            self.what = {gid: chosen[gid] for gid in self.entries
                         if gid in chosen}
        elif whole_model:
            self.what = dict.fromkeys(self.entries)
            self.rows = set(self.surfaces)
        else:
            if str(geometry_id) not in self.entries:
                raise PreconditionFailedError(
                    'geometry artifact does not exist',
                    details={'geometry_id': str(geometry_id)})
            self.what = {str(geometry_id): None}
            self.rows = {key for key in self.surfaces
                         if self._file_of_row.get(key) == str(geometry_id)}
        if not self.what and not self.rows:
            raise PreconditionFailedError('the case has no imported geometry '
                                          'to move')

    # -- the file and the patch a row stands for --------------------------- #

    def _files(self) -> dict:
        """``{row key: geometry id}`` of the surface rows."""
        named = {str(entry.get('name')): gid
                 for gid, entry in self.entries.items()}
        out = {}
        for key, row in self.surfaces.items():
            gid = _text(row.get('geometryId'))
            if gid not in self.entries:
                # A row written before rows carried their file.
                volume = (self.document['geometry'].get(
                    _text(row.get('volume'))) or {})
                gid = next((named[name] for name in (
                    _text(row.get('name')), _text(volume.get('name')))
                    if name in named), None)
            if gid:
                out[key] = gid
        return out

    def _patch(self, key) -> str | None:
        """The patch *key* stands for, ``None`` when it is the whole file."""
        entry = self.entries[self._file_of_row[key]]
        ids = moves.patch_ids(entry)
        uuid = _text(self.surfaces[key].get('patchUuid'))
        if uuid in ids:
            return uuid
        if len(ids) > 1:
            named = [str(patch.get('patch_uuid'))
                     for patch in entry.get('patches') or ()
                     if str(patch.get('name')) == _text(
                         self.surfaces[key].get('name'))]
            if len(named) == 1:
                return named[0]
        return None

    def _chosen(self, rows) -> dict:
        geometry = self.document.get('geometry') or {}
        if not isinstance(rows, (list, tuple)) or not rows:
            raise ValidationFailedError('rows names at least one geometry row')
        self.rows = set()
        for key in map(str, rows):
            row = geometry.get(key)
            if row is None:
                raise PreconditionFailedError(
                    'there is no such geometry row', details={'row': key})
            held = {key} & set(self.surfaces) or {
                other for other, surface in self.surfaces.items()
                if _text(surface.get('volume')) == key}
            if not held:
                raise ValidationFailedError(
                    f"{_text(row.get('name'))!r} has no imported surface to "
                    'move; edit its size and position instead',
                    details={'row': key})
            if key not in self.surfaces:
                self._bodies.append(key)
            elif _text(row.get('volume')) in geometry:
                self._faces.append(key)
            self.rows |= held
        what: dict = {}
        for key in self.rows & set(self._file_of_row):
            gid, uuid = self._file_of_row[key], self._patch(key)
            if uuid is None:
                others = [other for other, held in self._file_of_row.items()
                          if held == gid and other not in self.rows]
                if others:
                    raise ValidationFailedError(
                        f"{_text(self.surfaces[key].get('name'))!r} does not "
                        'say which surface of its file it is, so it cannot '
                        'move on its own; move the whole model instead',
                        details={'row': key, 'geometry_id': gid})
                what[gid] = None
            elif what.get(gid, ()) is not None:
                what.setdefault(gid, set()).add(uuid)
        return {gid: None if uuids is None
                or uuids >= set(moves.patch_ids(self.entries[gid])) else uuids
                for gid, uuids in what.items()}

    # -- the triangles, by the body they close ------------------------------ #

    def _polydata(self, gid):
        if gid not in self._read:
            self._read[gid] = GeometryArtifactStore._polydata(
                self.entries[gid])
        return self._read[gid]

    def _moving(self, gid) -> set[str]:
        if gid not in self.what:
            return set()
        uuids = self.what[gid]
        return set(moves.patch_ids(self.entries[gid])) if uuids is None \
            else set(uuids)

    def _pieces(self) -> list[tuple]:
        """``(geometry id, body, patches)``: every file, body by body.

        The body is the volume row its surfaces are under, or ``None`` for a
        surface of no volume.
        """
        owner = {}
        for key, gid in self._file_of_row.items():
            body = _text(self.surfaces[key].get('volume')) or None
            uuid = self._patch(key)
            for patch in ([uuid] if uuid else
                          moves.patch_ids(self.entries[gid])):
                owner[gid, patch] = body
        out: dict = {}
        for gid, entry in self.entries.items():
            for uuid in moves.patch_ids(entry):
                out.setdefault((gid, owner.get((gid, uuid))), set()).add(uuid)
        return [(gid, body, uuids) for (gid, body), uuids in out.items()]

    def check(self) -> None:
        """Refuse a body that is joined to surfaces that would stay."""
        if not self._bodies and not self._faces:
            return
        pieces = []
        for gid, body, uuids in self._pieces():
            moving = self._moving(gid)
            for part, moves_ in ((uuids & moving, True),
                                 (uuids - moving, False)):
                if part:
                    polydata = self._polydata(gid)
                    pieces.append((gid, part, (
                        polydata, moves.patch_cells(
                            self.entries[gid], polydata, part), body, moves_)))
        joined = set()
        for (gid, part, _piece), mask in zip(
                pieces, moves.torn([piece for _g, _p, piece in pieces])):
            if not mask.any():
                continue
            polydata, entry = self._polydata(gid), self.entries[gid]
            tags = GeometryArtifactStore._face_id_array(polydata)
            hit = set() if tags is None else set(np.unique(tags[mask]).tolist())
            numbers = moves.numbers_by_patch(entry, polydata)
            names = {str(patch.get('patch_uuid')): str(patch.get('name'))
                     for patch in entry.get('patches') or ()}
            joined |= {names[uuid] for uuid in part if uuid in names
                       and (len(part) == 1 or numbers.get(uuid, set()) & hit)} \
                or {str(entry.get('name'))}
        if joined:
            self.refuse(joined)

    def refuse(self, joined) -> None:
        geometry = self.document.get('geometry') or {}
        if not self._bodies:
            # DP-8857. A face goes with its body, as in the window.
            names, bodies = (sorted({_text(geometry[key].get('name'))
                                     for key in keys}) for keys in (
                self._faces, {_text(geometry[key].get('volume'))
                              for key in self._faces}))
            shown = ', '.join(map(repr, names[:6])) + (
                f' and {len(names) - 6} more' if len(names) > 6 else '')
            reason = (f'{shown} cannot move away from the other surfaces of '
                      f"the body {', '.join(map(repr, bodies[:6]))}.")
            raise ValidationFailedError(
                f'{reason} Move the body instead.',
                details={'error': 'body_is_joined', 'reason': reason,
                         'rows': sorted(self.rows),
                         'joined': sorted(map(str, joined))})
        names = [_text(geometry[key].get('name'))
                 for key in self._bodies or sorted(self.rows)]
        shown = sorted(map(str, joined))
        reason = ('{} cannot move on its own: it shares an edge or a face '
                  'with {}{}.').format(
            ', '.join(map(repr, names)), ', '.join(map(repr, shown[:6])),
            f' and {len(shown) - 6} more' if len(shown) > 6 else '')
        raise ValidationFailedError(
            f'{reason} Move the whole model instead, or split the shared '
            'surface first.',
            details={'error': 'body_is_joined', 'reason': reason,
                     'rows': sorted(self.rows),
                     'joined': shown})

    # -- the places that go with it ------------------------------------------ #

    def places(self) -> dict[str, list[str]]:
        """``{geometry id: the stored places its move takes along}``.

        A place goes with the innermost body it is in, and a place in no body
        with the model when all of it moves and the place lies within it: the
        seed of an external flow, far outside, stays where it is, unless the
        outer domain it is in moves too. A client that moves the files of one
        model one after the other gets the same answer: the place goes with
        the last of them.

        DP-7545. What :mod:`foammesh.core.geometry.tied` lists goes by the
        same rule, but a shape (a refinement box, a size field) goes with all
        of the model wherever it is. An authored outer domain, and a shape
        that is itself a part of the model, go only when the whole model is
        what was asked to move: a car is placed in its tunnel by moving the
        car. Typed sizes go with an even scale of all there is.
        """
        points = moves.places(self.document)
        things = tied.items(self.document)
        points |= {path: thing.centre for path, thing in things.items()}
        even = moves.keeps_shape(self.matrix) \
            and tied.grown(self.matrix) != 1.0
        sizes = tied.lengths(self.document, 1.0)[1]
        if even and sizes:
            points[tied.LENGTHS] = None
        if not self.what or not (
                points or sizes or tied.left(self.document, self.matrix)):
            return {}
        entries = list(self.entries.values())
        had = {gid: moves.times(entry, self.matrix)
               for gid, entry in self.entries.items()}
        least = min(had[gid][uuid] for gid in self.what
                    for uuid in self._moving(gid))
        points = {path: point for path, point in points.items()
                  if sum(moves._same(move['matrix'], self.matrix)
                         for move in moves.carried(entries, path)) <= least}
        back = np.linalg.inv(self.matrix)
        bodies: dict = {}
        for gid, body, uuids in self._pieces():
            now = uuids & self._moving(gid)
            ahead = {uuid for uuid in uuids - now if had[gid][uuid] > least}
            polydata = self._polydata(gid)
            for part, kind in ((now, 'now'), (ahead, 'ahead'),
                               (uuids - now - ahead, 'stays')):
                if not part:
                    continue
                cells = moves.patch_cells(self.entries[gid], polydata, part)
                self._parts.append((kind, moves.bounds([(polydata, cells)])))
                soup = (polydata, cells) if kind != 'ahead' else (
                    moves.moved_triangles(polydata, back, cells), cells)
                held = bodies.setdefault(body or ('file', gid),
                                         {'kinds': set(), 'soups': []})
                held['kinds'].add(kind)
                held['soups'].append(soup)
        self._everything = everything = all(
            'stays' not in held['kinds'] for held in bodies.values())
        paths = [path for path, point in points.items() if point is not None]
        xyz = np.array([points[path] for path in paths], float).reshape(-1, 3)
        best = [(np.inf, None)] * len(paths)
        for held in bodies.values():
            if held['kinds'] == {'ahead'}:
                continue
            box = moves.bounds(held['soups'])
            if box is None:
                continue
            size = float(np.linalg.norm(box[1] - box[0]))
            for index in np.flatnonzero(moves.encloses(held['soups'], xyz)):
                if size < best[index][0]:
                    best[index] = (size, 'stays' not in held['kinds'])
        within = {path: goes for path, (_size, goes) in zip(paths, best)}
        box = moves.bounds([soup for held in bodies.values()
                            for soup in held['soups']])
        room = []
        if everything and box is not None:
            room = [box, *filter(None, (
                self._domain(*box) if self.whole and self._domain else None,))]

        def goes(path) -> bool:
            thing, point = things.get(path), points[path]
            if path == tied.LENGTHS:
                return everything and (self.whole or not any(
                    other.kind == tied.DOMAIN for other in things.values()))
            if thing is None:
                return within[path] or (within[path] is None and any(
                    np.all(np.greater_equal(point, box[0]))
                    and np.all(np.less_equal(point, box[1]))
                    for box in room))
            if thing.kind != tied.SHAPE:
                return self.whole
            return everything or bool(within.get(path))
        taken = [path for path in points if goes(path)]
        self._went = set(taken)
        self._stayed = [path for path in points if path not in self._went]
        return {gid: taken for gid in self.what} if taken else {}

    def carry_out(self, store, save=True) -> tuple[dict, list]:
        """Check the move and write it: the places that go along, and the
        entries that moved."""
        try:
            self.check()
            places = self.places()
            beside = {} if save else {'save': False, 'read': self._read}
            return places, store.move(
                self.what, self.operations, places, **beside) \
                if self.what else []
        except KeyError as error:
            raise PreconditionFailedError(
                'geometry artifact does not exist',
                details={'geometry_id': str(error.args[0])}) from error
        except moves.BodyNotApart as error:
            self.refuse(error.joined)
        except (OSError, TypeError, ValueError) as error:
            raise ValidationFailedError(str(error)) from error

    def found(self) -> dict:
        """What :meth:`places` found, for the same move in another process
        (:meth:`know`)."""
        return {'everything': self._everything, 'went': sorted(self._went),
                'stayed': self._stayed,
                'parts': [[kind, None if box is None
                           else [np.asarray(end).tolist() for end in box]]
                          for kind, box in self._parts]}

    def know(self, found) -> None:
        self._everything = found['everything']
        self._went, self._stayed = set(found['went']), found['stayed']
        self._parts = [(kind, box and tuple(map(np.array, box)))
                       for kind, box in found['parts']]

    # -- what the person is told --------------------------------------------- #

    def notes(self, told) -> list[str]:
        """What could not follow, or only in part (*told*, from
        :func:`follow`): one sentence each, for the person who moved it."""
        out = []
        things = tied.items(self.document)
        names = {path: thing.label for path, thing in things.items()}

        def held(why):
            return [names[path] for path, reason in told['partly'].items()
                    if reason == why]
        lined = held(tied.LINED_UP)
        if lined:
            out.append(f'{tied.names(lined)} cannot turn, because a box or a '
                       'band lies along x, y and z. A box went with its '
                       'centre and kept its size; a band stayed. Check '
                       'what they cover.')
        rounded = held(tied.ROUND)
        if rounded:
            out.append(f'{tied.names(rounded)} stayed round: the scale is '
                       'not the same in x, y and z, so the radius grew by '
                       'the mean of the three. Check what '
                       f'{tied.verb(rounded, "it covers", "they cover")}.')
        if held(tied.INSIDE_OUT):
            out.append('The background blocks stayed where they were: '
                       'mirrored, they would be inside out.')
        went = tied.sides_went(told['settings'])
        if went and self.document['gmsh']['farfield'].get('enabled'):
            out.append(went)
        out += self._sizes()
        if not self._everything:
            return out + self._let_go(things)
        outer = [names[path] for path in self._stayed
                 if path in things and things[path].kind == tied.DOMAIN]
        if outer:
            out.append(f'{tied.names(outer)} did not move: the outer domain '
                       'moves only with the whole model.')
        walls = [names[path] for path in self._stayed
                 if path in things and things[path].kind == tied.PART]
        if walls:
            out.append(f'{tied.names(walls)} did not move: a drawn shape that '
                       'is a wall or an interface of the mesh moves only with '
                       'the whole model.')
        seeds = [self._point_name(path) for path in self._stayed
                 if path not in things and path != tied.LENGTHS]
        if seeds:
            out.append(
                f'{tied.names(seeds)} '
                f'{tied.verb(seeds, "lies", "lie")} outside the model and did '
                'not move. Check that '
                f'{tied.verb(seeds, "it is", "they are")} still in the right '
                'space.')
        return out + tied.left(self.document, self.matrix)

    def _sizes(self) -> list[str]:
        """What became of the typed cell sizes and layer heights."""
        linear = self.matrix[:3, :3]
        if np.allclose(linear @ linear.T, np.eye(3), rtol=0, atol=1e-9):
            return []
        went = tied.LENGTHS in self._went
        factor = tied.grown(self.matrix)
        _changed, sizes = tied.lengths(self.document, factor if went else 1.0)
        if not sizes:
            return []
        if went:
            return [f'The typed sizes were scaled by {factor:.6g} with the '
                    f'model: {tied.listed(sizes)}.']
        return ['The typed sizes were not scaled: '
                f'{tied.listed(sizes)}. Check them against the new size of '
                'the model.']

    def _let_go(self, things) -> list[str]:
        """The shapes that touched what moved, and touch nothing now."""
        parts = [(kind, box) for kind, box in self._parts if box is not None]
        moved = [_moved_box(self.matrix, box) if kind == 'now' else box
                 for kind, box in parts]
        alone = [things[path].label for path in self._stayed
                 if path in things and things[path].low is not None
                 and any(kind == 'now' and not tied.apart(
                     things[path].low, things[path].high, *box)
                     for kind, box in parts)
                 and all(tied.apart(things[path].low, things[path].high, *box)
                         for box in moved)]
        return [f'{tied.names(alone)} did not move and '
                f'{tied.verb(alone, "touches", "touch")} no part of the model '
                'any more.'] if alone else []

    def _point_name(self, path) -> str:
        row = self.document
        for name in path.split('/')[:-1]:
            row = row.get(name) or {}
        name = _text(row.get('name')) or _text(row.get('groupName'))
        return f'the point of {name!r}'


def _moved_box(matrix, box):
    """The box round *box* after *matrix*."""
    corners = np.array([[box[(index >> axis) & 1][axis] for axis in range(3)]
                        for index in range(8)])
    corners = corners @ matrix[:3, :3].T + matrix[:3, 3]
    return corners.min(0), corners.max(0)


def follow(data, before, after, *, matrix, rows, places, drawn=None,
           apart=None) -> dict:
    """Carry a move of the geometry into *data*, a working copy of the case.

    *before* and *after* are the store's entries around it, *rows* the keys of
    the surface rows that moved, *places* the paths of the stored points that
    went along. Answers what changed, for the operation's payload.

    DP-8184. Of a large geometry *drawn* and *apart* were worked out beside
    the window: ``{path: (the copy drawn, the same moved)}`` and what
    :func:`contacts` answers.
    """
    document = data.data()
    verdicts = _verdicts(document)
    points, settings, partly = _apply(data, matrix, rows, places,
                                      drawn or {})
    told = {'places': points, 'settings': settings, 'partly': partly,
            'pairs': _pairs(data, document, before, after, matrix)}
    _keep_verdicts(data, verdicts, before, after)
    _contacts(data, document, before, after, apart)
    return told


def _apply(data, matrix, rows, places, ready=None
           ) -> tuple[dict, dict, dict]:
    """Move the stored *places* and the drawn copies of *rows*.

    Answers the points and the other values as they are now, and why a thing
    went only in part (``{path: reason}``).
    """
    document, told, settings, partly = data.data(), {}, {}, {}
    stored = moves.places(document)
    for path in sorted(places):
        if path not in stored:
            changed, why = tied.carry(document, path, matrix)
            for field, value in changed.items():
                data.setValue(field, value)
            settings |= changed
            if why:
                partly[path] = why
            continue
        point = [float(round(value, 12)) for value
                 in (matrix @ [*stored[path], 1.0])[:3]]
        for axis, value in zip('xyz', point):
            data.setValue(f'{path}/{axis}', value)
        told[path] = point
    for key in rows:
        path = (document.get('geometry') or {}).get(key, {}).get('path')
        drawn = data.geometryPolyData(path) if path else None
        if drawn is not None:
            was, moved = (ready or {}).get(path) or (None, None)
            data.updateGeometryPolyData(
                path, moved if was is drawn
                else moves.moved_triangles(drawn, matrix))
    return told, settings, partly


def _pairs(data, document, before, after, matrix) -> list[str]:
    """Carry *matrix* into each pair whose two sides have both had it.

    A pair has moved as often as the side that moved less, so moving one side
    and then the other is moving the pair once, and a restored revision that
    takes a move from one side takes it from the pair.
    """
    matrix = np.asarray(matrix, float).reshape(4, 4)

    def counted(entries):
        return {uuid: number for entry in entries
                for uuid, number in moves.times(entry, matrix).items()}
    had, has = counted(before), counted(after)
    told = []
    for path, row, sides, form in moves.pairs(document):
        if not all(side in had and side in has for side in sides):
            continue
        more = min(has[side] for side in sides) \
            - min(had[side] for side in sides)
        if not more:
            continue
        changed = moves.moved_pair(
            row, np.linalg.matrix_power(matrix, more), form)
        for field, value in changed.items():
            data.setValue(f'{path}/{field}', float(round(value, 12)))
        if changed:
            told.append(path)
    return told


def _verdicts(document) -> dict:
    """``{relation key: (verdict, reason)}`` of the periodic pairs whose
    measurement still stands."""
    out = {}
    for key, relation in (document.get('surfaceRelations') or {}).items():
        verdict = _text(relation.get('verification'))
        if _text(relation.get('kind')) == model.PERIODIC \
                and verdict not in ('', 'unverified') \
                and _text(relation.get('verificationKey')) == \
                model.periodic_verification_key(document, relation):
            out[str(key)] = (verdict, _text(relation.get('verificationReason')))
    return out


def _keep_verdicts(data, verdicts, before, after) -> None:
    """Say of each measured periodic pair whether the measurement holds.

    Two sides that moved as one match as they did, so the pair keeps its
    verdict under its moved transform; without this every turned model read
    ``unverified`` from then on. A side that moved without the other, or a
    sector scaled unevenly, is a pair nobody has measured: its verdict goes,
    and the next run measures it.
    """
    if not verdicts:
        return
    document = data.data()
    model.sync_periodic_relations(document)

    def stands(entries):
        return {uuid: moves.net_move(entry, uuid) for entry in entries
                for uuid in moves.patch_ids(entry)}
    was, now = stands(before), stands(after)
    for key, (verdict, reason) in verdicts.items():
        relation = document['surfaceRelations'].get(key)
        sides = [_text(relation.get(f'{name}PatchUuid'))
                 for name in ('owner', 'neighbour')] if relation else []
        if not sides or not all(side in was and side in now
                                for side in sides):
            continue
        first, second = (now[side] @ np.linalg.inv(was[side])
                         for side in sides)
        if all(moves._near(item, np.eye(4)) for item in (first, second)):
            continue
        holds = moves._near(first, second) and (
            _text(relation.get('transform')).startswith('translat')
            or moves.keeps_shape(first))
        for field, value in (
                ('verification', verdict if holds else 'unverified'),
                ('verificationReason', reason if holds else ''),
                ('verificationKey', model.periodic_verification_key(
                    document, relation) if holds else '')):
            data.setValue(f'surfaceRelations/{key}/{field}', value)


def _contacts(data, document, before, after, apart=None) -> None:
    """Say of each coincident pair whether its sides still are."""
    if apart is None:
        apart = contacts(document, before, after)
    for key, away in apart.items():
        relation = (document.get('surfaceRelations') or {}).get(key)
        if relation is None:
            continue
        marker = _text(relation.get(model.COINCIDENT_SIDES))
        record = dict(relation)
        model.set_apart(record, away)
        if record[model.COINCIDENT_SIDES] != marker:
            data.setValue(f'surfaceRelations/{key}/{model.COINCIDENT_SIDES}',
                          record[model.COINCIDENT_SIDES])


def contacts(document, before, after) -> dict:
    """``{relation key: whether its sides are apart}`` of the coincident
    pairs with a side that changed."""
    changed = {str(entry['geometry_id']): entry for entry in after}
    was = {str(entry['geometry_id']): entry for entry in before}
    owner = {uuid: gid for gid, entry in changed.items()
             for uuid in moves.patch_ids(entry)}
    read, out = {}, {}

    def side(uuid):
        gid = owner[uuid]
        if gid not in read:
            read[gid] = GeometryArtifactStore._polydata(changed[gid])
        return read[gid], moves.patch_cells(changed[gid], read[gid], [uuid])

    for key, relation in (document.get('surfaceRelations') or {}).items():
        marker = _text(relation.get(model.COINCIDENT_SIDES))
        sides = [_text(relation.get(f'{name}PatchUuid'))
                 for name in ('owner', 'neighbour')]
        if (not marker or marker.removesuffix(model.APART)
                != model.sides_token(relation)
                or not all(uuid in owner for uuid in sides)
                or all(was.get(owner[uuid], {}).get('revision')
                       == changed[owner[uuid]].get('revision')
                       for uuid in sides)):
            continue
        out[str(key)] = not moves.coincident(*map(side, sides))
    return out


def follow_back(data, before, after, geometry_id: str) -> bool:
    """:func:`follow` for a restored revision. Answers whether anything moved.

    The revision went back over some moves, newest first, and may have gone
    forward over others. A place goes back once no file that took it along is
    still moved: one file of three going back leaves it where it is.
    """
    held = [{str(entry['geometry_id']): entry for entry in entries}
            for entries in (before, after)]
    if any(geometry_id not in entries for entries in held):
        return False
    left, right = (moves.chain(entries[geometry_id]) for entries in held)
    same = 0
    while same < min(len(left), len(right)) \
            and left[same]['id'] == right[same]['id']:
        same += 1
    steps = [(move, True) for move in reversed(left[same:])] \
        + [(move, False) for move in right[same:]]
    if not steps:
        return False
    others = [entry for gid, entry in held[1].items() if gid != geometry_id]
    document = data.data()
    verdicts = _verdicts(document)
    for move, undone in steps:
        matrix = np.asarray(move['matrix'], float).reshape(4, 4)
        if undone:
            matrix = np.linalg.inv(matrix)
        uuids = move.get('patches')
        rows = {str(key) for key, row
                in (document.get('geometry') or {}).items()
                if _text(row.get('geometryId')) == geometry_id
                and row.get('path')
                and (uuids is None or _text(row.get('patchUuid')) in uuids)}
        places = [place for place in move.get('places') or ()
                  if move['id'] not in {item['id'] for item
                                        in moves.carried(others, place)}]
        _apply(data, matrix, rows, places)
    for matrix in _distinct([move['matrix'] for move, _undone in steps]):
        _pairs(data, document, before, after, matrix)
    _keep_verdicts(data, verdicts, before, after)
    _contacts(data, document, before, after)
    return True


def _distinct(matrices) -> list:
    out = []
    for matrix in matrices:
        if not any(moves._same(matrix, other) for other in out):
            out.append(matrix)
    return out
