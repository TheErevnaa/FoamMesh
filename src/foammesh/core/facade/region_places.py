"""Is a region's point still in the space it was put in? (DP-7993)

A region is a point, and the geometry round it can change afterwards: a body
imported, moved, scaled, turned or removed can take the point into another
space. MEASURED: the point the program had placed in a duct stayed where it
was when a box was imported round it, the inside of the box is an enclosed
space like any other, and the mesh was that box, one cell, accepted.

So the bodies round a point are noted with it, before a command that can
change the geometry, and compared with the bodies round it now. A body stands
for its file: a move or a repair gives it a new surface and it stays the same
body. A drawn shape said to be a wall is a body too (DP-8332). The notes are a record of the case, ``foammesh/region_places.json``: no
setting, no step of the history.

DP-8078. They go where the case goes: into its project file, a copy, a new
version. They were in the cache folder, which stays behind, so a point left in
another body was taken as right once the case was opened again, and the inside
of that body was meshed. A point of the program's own that comes without a
note is judged by the bodies round it (:func:`_meant`); of a point a person
set nothing is claimed without one.

DP-8141. A point somebody sets is noted afresh, one set to where it already
was too: that is an answer to what was said of it, and from then on the point
is that person's (``by_hand``), also when the program had placed it there. The
notes go back and forward with the steps of the history (:func:`with_step`).

DP-8055. The file is written only at the end of a command that writes the case.
A dry run, a preview, a page or any other reading notes what it finds in
memory, and leaves the folder of the case as it was.
"""
from __future__ import annotations

import json
import logging
import math
import threading
import uuid
from pathlib import Path
from typing import NamedTuple

import numpy as np

from foammesh.core.project.events import Event
from foammesh.support.utils import replace_retrying

from .read_only import writes_the_case

logger = logging.getLogger(__name__)

FILE = 'region_places.json'
#: The points remembered: the ones of the regions now, and of an Undo.
KEEP = 60
#: How far from a whole number the turns round a point are for an open surface.
_WHOLE = 0.02
#: Bytes of surfaces above which a page does not ask for more than is known.
_LARGE = 20_000_000
#: The commands that take the points of the regions along with a body.
CARRIES = frozenset({'geometry.transform', 'geometry.repair.rollback'})
#: DP-8141. The commands by which somebody sets the points of the regions.
SETS = ('regions.items.', 'configuration.', 'geometry.fluid_regions.apply',
        'geometry.import_foamcad')
#: The parts of a note that say something: the others were read from them.
SAID = ('staged', 'by_hand', 'own', 'judge')


class Place(NamedTuple):
    """What became of a point: the bodies round it, the innermost first."""
    #: The geometry is not the one the point was put into.
    changed: bool
    #: It is in another space than the one it was put in.
    moved: bool
    before: list
    now: list
    #: DP-8076. The run found no better point for the program's own region.
    stays: bool = False


# -- the bodies round a point ------------------------------------------------ #

def _solid_angles(corners, point):
    a, b, c = np.moveaxis(corners - point, 1, 0)
    la, lb, lc = (np.linalg.norm(v, axis=1) for v in (a, b, c))
    above = np.einsum('ij,ij->i', a, np.cross(b, c))
    below = (la * lb * lc + np.einsum('ij,ij->i', a, b) * lc
             + np.einsum('ij,ij->i', b, c) * la
             + np.einsum('ij,ij->i', c, a) * lb)
    return 2.0 * np.arctan2(above, below)


def _pieces(triangles, count):
    """The number of the connected piece each triangle belongs to."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    rows = np.concatenate([triangles[:, 0], triangles[:, 1]])
    columns = np.concatenate([triangles[:, 1], triangles[:, 2]])
    _found, label = connected_components(coo_matrix(
        (np.ones(len(rows), np.int8), (rows, columns)), (count, count)),
        directed=False)
    return label[triangles[:, 0]]


def _welded(triangles, points):
    """*triangles* on one copy of each corner: the named surfaces of one file
    can each have their own."""
    size = max(float(np.ptp(points, axis=0).max()), 1e-300)
    _, first = np.unique(np.round(points / (size * 1e-6)).astype(np.int64),
                         axis=0, return_inverse=True)
    return np.asarray(first).reshape(-1)[triangles]


class Bodies:
    """The staged surfaces, asked for the bodies round a point."""

    def __init__(self, rows):
        """*rows*: ``(id, name, polydata)`` of each file."""
        from foammesh.core.geometry.moves import _corners

        self._files = []
        for identity, name, polydata in rows:
            if polydata is None or not polydata.GetNumberOfCells():
                continue
            triangles, points = _corners(polydata)
            label = _pieces(triangles, len(points))
            if label.max() > 0:
                # Named surfaces of one file may only touch in space.
                label = _pieces(_welded(triangles, points), len(points))
            _, label = np.unique(label, return_inverse=True)
            self._files.append((str(identity), str(
                identity if name is None else name),
                                points[triangles], label.reshape(-1)))

    def bounds(self, leave_out=()):
        """``(low, high)`` of every file but *leave_out*, or ``None``."""
        boxes = [corners.reshape(-1, 3) for identity, _n, corners, _l
                 in self._files if identity not in leave_out]
        if not boxes:
            return None
        return (np.min([box.min(axis=0) for box in boxes], axis=0),
                np.max([box.max(axis=0) for box in boxes], axis=0))

    def around(self, point) -> list[dict]:
        """``[{'ids', 'name', 'rank', 'size', 'box'}]``, the innermost
        first.

        *rank* counts the closed shells of one file inside each other, so the
        hollow of a body is told from its material. Surfaces that close only
        together (an inlet, a wall and an outlet) are one body of them all.
        """
        return self._look(point)[0]

    def outside_all(self, point) -> bool:
        """Whether *point* is outside every body, and none is open there: a
        body that leaks has no inside to be out of."""
        found, unclosed = self._look(point)
        return not found and not unclosed

    def _look(self, point) -> tuple:
        point = np.asarray(point, float)
        found, open_ = [], []
        for identity, name, corners, label in self._files:
            turns = np.zeros(int(label.max()) + 1)
            for start in range(0, len(corners), 200_000):
                part = slice(start, start + 200_000)
                turns += np.bincount(label[part], _solid_angles(
                    corners[part], point), len(turns)) / (4.0 * math.pi)
            shells = []
            for piece, turn in enumerate(np.abs(turns)):
                if abs(turn - round(turn)) > _WHOLE:
                    open_.append((identity, name, float(turns[piece]),
                                  corners[label == piece]))
                elif round(turn):
                    held = corners[label == piece]
                    shells.append((_size(held), _box(held)))
            for rank, (size, box) in enumerate(sorted(shells, reverse=True)):
                found.append({'ids': [identity], 'name': name, 'rank': rank,
                              'size': size, 'box': box})
        closed_together = abs(sum(row[2] for row in open_)) > 0.5
        if closed_together:
            names = dict((row[0], row[1]) for row in open_)
            held = np.concatenate([row[3] for row in open_])
            found.append({
                'ids': sorted(names),
                'name': ', '.join(filter(None, names.values())),
                'rank': 0,
                'size': _size(held), 'box': _box(held)})
        return (sorted(found, key=lambda shell: shell['size']),
                bool(open_) and not closed_together)


def _box(corners) -> list:
    flat = corners.reshape(-1, 3)
    return [*map(float, flat.min(axis=0)), *map(float, flat.max(axis=0))]


def _size(corners) -> float:
    flat = corners.reshape(-1, 3)
    return float(np.prod(np.maximum(np.ptp(flat, axis=0), 1e-300)))


def same_body(first: dict, second: dict) -> bool:
    return (first['rank'] == second['rank']
            and bool(set(first['ids']) & set(second['ids'])))


def same_space(first: list, second: list) -> bool:
    """Whether two points with these bodies round them are in one body."""
    if not first or not second:
        return not first and not second
    # The wall of a hole and the body that fills it are one shell in two
    # files: which of them stands first says nothing.
    return any(same_body(one, other) for one in _innermost(first)
               for other in _innermost(second))


def _innermost(around: list) -> list:
    """The first shell of *around*, and those that lie on it. Two bodies of
    one size that only overlap do not lie on each other."""
    if any('box' not in shell for shell in around):
        return around[:1]               # noted by an earlier version
    box = np.asarray(around[0]['box'])
    near = 1e-3 * float((box[3:] - box[:3]).max())
    return [shell for shell in around
            if np.abs(np.asarray(shell['box']) - box).max() <= near]


# -- the notes --------------------------------------------------------------- #

def _key(point) -> str:
    return ' '.join(repr(float(value)) for value in point)


def _notes(session) -> dict:
    notes = getattr(session, '_region_places', None)
    if notes is None:
        notes = session._region_places = _on_disk(session)
        _without_a_note(session, notes)
    return notes


def _without_a_note(session, notes) -> None:
    """DP-8078: the program's own point of a case opened without its note is
    not taken as right: it is judged against the geometry it came with."""
    missing = {key: point for key, point in points(session).items()
               if _key(point) not in notes}
    if not missing:
        return
    from .domain_operations import DomainOperations
    try:
        key = DomainOperations()._own_default_region(
            session, session.state.db.getElements('region'))
        staged = _now(session)
    except Exception:  # noqa: BLE001 - nothing is claimed then
        return
    if str(key) in missing and staged:
        notes[_key(missing[str(key)])] = {
            'staged': staged, 'around': None, 'judge': True}
        session._region_places_new = True


def _meant(around: list) -> list:
    """The bodies the program's own point was placed in, of those round it.

    It is placed in the largest space. A body of another file round it that
    takes up less than half of the body it stands in is therefore not where
    it was placed: it was put round the point later.
    """
    rows = list(around)
    while rows:
        outer = next((at for at, row in enumerate(rows)
                      if not set(row['ids']) & set(rows[0]['ids'])), None)
        if outer is None or 2.0 * rows[0]['size'] >= rows[outer]['size']:
            break
        rows = rows[outer:]
    return rows


def _found_round(found: dict, point) -> list:
    """The bodies round *point* when it was noted."""
    around = bodies_of(found['staged']).around(point)
    return _meant(around) if found.get('judge') else around


def _path(session) -> Path:
    return Path(session.case_path) / 'foammesh' / FILE


def _keep(session) -> None:
    """The notes are new: for :func:`_write`, when a command may."""
    notes = _notes(session)
    while len(notes) > KEEP:
        del notes[next(iter(notes))]
    session._region_places_new = True


def _may_write(session, command, kind_of) -> bool:
    """Whether *command* writes the case, so that the notes may be too."""
    given = command.parameters or {}
    return (not getattr(session, 'read_only', False)
            and not given.get('dry_run') and not given.get('preview')
            and not command.operation.endswith(('preview', 'dry_run'))
            and writes_the_case(command.operation, kind_of(command.operation),
                                given, session.case_path))


def _write(session) -> None:
    if not getattr(session, '_region_places_new', False):
        return
    notes = _notes(session)
    session._region_places_new = False
    path = _path(session)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix('.tmp')
        # DP-8169. A folder copied by hand is of another case.
        temporary.write_text(json.dumps(_respelt(
            notes, str(session.case_path), _HERE)), encoding='utf-8')
        replace_retrying(temporary, path)
    except OSError as error:
        logger.info('the places of the regions were not kept: %s', error)


def save(session) -> None:
    """DP-8078: the case is saved, and its project file is written next."""
    try:
        note(session)
        _write(session)
    except Exception:  # noqa: BLE001 - a note, never a reason to stop
        logger.info('the places of the regions were not kept', exc_info=True)


def _entries(session) -> list[dict]:
    from foammesh.core.geometry import GeometryArtifactStore
    return [entry for entry in GeometryArtifactStore(
        session.case_path).entries() if isinstance(entry, dict)]


def _staged(entries) -> list:
    # DP-9439. An interface closes a body with its skins and is no body: it
    # has no name here, so no message calls it one.
    return sorted([str(entry.get('geometry_id')),
                   '' if entry.get('interface_of')
                   else str(entry.get('name') or ''),
                   str(entry.get('artifact') or '')] for entry in entries)


#: DP-8332. What a drawn wall has in place of a file: its shape follows.
_DRAWN = 'drawn:'


def drawn_walls(session) -> list:
    """The rows, as :func:`_staged` gives them, of the drawn shapes that are
    walls of the mesh: they are in no file.

    The one place that says which they are, for all who judge a point: the
    spaces Detect finds, the point it suggests, the check of a point, the
    placing again and the launch (DP-8321, DP-8332).
    """
    from foammesh.core.engine.interface_intent import meshes_the_solids
    from foammesh.core.engine.registry import configured_engine_id
    from foammesh.core.engine.snappy import SnappyMeshingEngine

    db = getattr(session.state, 'db', None)
    if db is None:
        return []
    # Asked for round every command, and read from the settings alone.
    revision = getattr(session, 'authored_revision', None)
    kept = getattr(session, '_region_places_drawn', None)
    if (revision is not None and kept is not None
            and kept[0] == revision and kept[1] is db):
        return kept[2]
    try:
        rows = [] if meshes_the_solids(
            configured_engine_id(db)) else sorted(
            [f'drawn {key}', name, _DRAWN + json.dumps(shape, sort_keys=True)]
            for key, name, shape in SnappyMeshingEngine.drawn_wall_shapes(db))
    except Exception:  # noqa: BLE001 - the run says what is wrong
        logger.info('the drawn walls were not read', exc_info=True)
        rows = []
    if revision is not None:
        session._region_places_drawn = revision, db, rows
    return rows


def surface_of(artifact: str):
    """The surface of a row: of its file, or of the shape drawn."""
    if artifact.startswith(_DRAWN):
        from foammesh.core.engine.snappy import SnappyMeshingEngine
        return SnappyMeshingEngine.drawn_surface(
            json.loads(artifact[len(_DRAWN):]))
    from foammesh.core.geometry import GeometryArtifactStore
    return GeometryArtifactStore._polydata({'artifact': artifact})


def files_of(staged) -> list:
    """The files of the rows *staged*; a drawn wall has none."""
    return [row[2] for row in staged if not row[2].startswith(_DRAWN)]


def _now(session) -> list:
    """The bodies the case has now: its files, and with them its drawn
    walls."""
    staged = _staged(_entries(session))
    return staged and staged + drawn_walls(session)


def _signature(staged) -> list:
    return [[identity, artifact] for identity, _name, artifact in staged]


#: In a thread of :func:`_beside`: the case, the points and what is known.
_here = threading.local()


async def _beside(session, work, *args, points):
    """*work* off the thread the window runs on. DP-8091: with a surface of a
    million triangles it held the window all the same, 4.7 s at a changed
    point, so there :func:`bodies_of` asks a process of its own, once for all
    of *points*."""
    from foammesh.support.vtk_threads import vtk_run_in_background

    def run():
        _here.asked = (session.case_path, list(points), {})
        try:
            return work(*args)
        finally:
            _here.asked = None

    return await vtk_run_in_background(run)


class _Told:
    """What a process of its own said of the bodies round some points."""

    def __init__(self, told):
        self._boxes = told['boxes']
        self._round = {_key(point): (around, outside)
                       for point, around, outside in told['round']}

    def around(self, point) -> list[dict]:
        return json.loads(json.dumps(self._round[_key(point)][0]))

    def outside_all(self, point) -> bool:
        return self._round[_key(point)][1]

    def bounds(self, leave_out=()):
        boxes = [(low, high) for identity, low, high in self._boxes
                 if identity not in leave_out]
        if not boxes:
            return None
        return (np.min([low for low, _high in boxes], axis=0),
                np.max([high for _low, high in boxes], axis=0))


def tell(staged, points) -> dict:
    """What :class:`_Told` is made of, worked out here."""
    bodies = _read(staged)
    return {'boxes': [[identity, *(side.tolist() for side in bodies.bounds(
                {other[0] for other in bodies._files} - {identity}))]
                      for identity in {row[0] for row in bodies._files}],
            'round': [[list(point), bodies.around(point),
                       bodies.outside_all(point)] for point in points]}


def bodies_of(staged):
    asked = getattr(_here, 'asked', None)
    if asked is not None:
        from . import region_answers

        case_path, points, known = asked
        key = json.dumps(staged)
        if key not in known:
            told = region_answers.bodies_round(case_path, staged, points)
            known[key] = _read(staged) if told is None else _Told(told)
        return known[key]
    return _read(staged)


def _read(staged) -> Bodies:
    return Bodies([(identity, name, surface_of(artifact))
                   for identity, name, artifact in staged])


class _Staged:
    """The bodies of the surfaces the case has now, with what was answered
    kept: a page asks again at every refresh, and the surfaces are large."""

    def __init__(self, staged):
        self.signature = _signature(staged)
        self._staged, self._answers = staged, {}

    def identities(self) -> set:
        """The files staged now."""
        return {row[0] for row in self._staged}

    def around(self, point) -> list[dict]:
        self.look_round([point])
        return self._answers[_key(point)]

    def look_round(self, points) -> None:
        """Answer all of *points*, reading the surfaces once."""
        new = {_key(point): point for point in points
               if _key(point) not in self._answers}
        if new:
            bodies = bodies_of(self._staged)
            self._answers.update(
                (key, bodies.around(point)) for key, point in new.items())

    def at_once(self, points) -> bool:
        """Whether *points* are answered without a wait worth the name: a
        million triangles take half a second a point (measured)."""
        if all(_key(point) in self._answers for point in points):
            return True
        try:
            return sum(Path(artifact).stat().st_size
                       for artifact in files_of(self._staged)) < _LARGE
        except OSError:
            return False


def staged_bodies(session) -> _Staged:
    staged = _now(session)
    kept = getattr(session, '_region_places_staged', None)
    if kept is None or kept.signature != _signature(staged):
        kept = session._region_places_staged = _Staged(staged)
    return kept


def points(session) -> dict:
    """``{key: point}`` of the regions that have one."""
    found = {}
    try:
        regions = dict(session.state.db.getElements('region') or {})
    except Exception:  # noqa: BLE001 - a project without regions
        return found
    for key, region in regions.items():
        try:
            found[str(key)] = [float(v) for v in region.vector('point')]
        except Exception:  # noqa: BLE001 - the seed checks refuse it
            continue
    return found


def note(session) -> None:
    """Remember the geometry now for each region point not noted yet."""
    new = [point for point in points(session).values()
           if not (_notes(session).get(_key(point)) or {}).get('staged')]
    if not new:
        return
    staged = _now(session)
    if not staged:
        return
    for point in new:
        _notes(session)[_key(point)] = {
            **(_notes(session).get(_key(point)) or {}),
            'staged': staged, 'around': None}
    _keep(session)


def note_again(session, point, *, placed=False) -> None:
    """The place of the program's own *point* is right as it is now: never
    said of a point the page has just called wrong (DP-8076). *placed*: the
    program has just put it there."""
    _anew(session, point, placed=placed,
          **({'own': True} if own(session, point) else {}))


def _anew(session, point, *, placed, **whose) -> None:
    """Note *point* with the geometry as it is now.

    DP-8161. A point *placed* there begins a new stay at these figures; an
    answer given to a point left where it is belongs to the stay it is in.
    An Undo of the placing brings the note of the earlier stay back.
    """
    before = _notes(session).pop(_key(point), None) or {}
    whose['stay'] = uuid.uuid4().hex if placed else before.get('stay')
    # Without a geometry the note waits for one (:func:`note`).
    _notes(session)[_key(point)] = {
        'staged': _now(session), 'around': None, **whose}
    _keep(session)


def stays(session, point) -> None:
    """DP-8076: *point* is in the wrong space, and there is no better one: it
    is said for as long as the geometry is this one, and never noted as
    right."""
    judged = (_notes(session).get(_key(point)) or {}).get('judged')
    if judged and not judged.get('stays'):
        judged['stays'] = True
        _keep(session)


def own(session, point) -> bool:
    """Whether *point* is one the program placed, taken along with a body."""
    return bool((_counting(session).get(_key(point)) or {}).get('own'))


def by_hand(session, point) -> bool:
    """DP-8141: whether somebody set *point*, if only to where it was."""
    return bool((_counting(session).get(_key(point)) or {}).get('by_hand'))


def _look_round(session, seeds) -> None:
    """The bodies round each noted point of *seeds*, while the surfaces it
    was put into are there."""
    for point in seeds:
        found = _notes(session).get(_key(point))
        if found is not None and found.get('around') is None:
            found['around'] = _found_round(found, point)
            _keep(session)


def judge(session, point) -> Place | None:
    """What became of *point*, or ``None`` when nothing is known."""
    found = _heard(session).get(_key(point))
    if found is None or not found.get('staged'):
        return None
    staged = _now(session)
    if not staged or (not found.get('judge') and _signature(staged)
                      == _signature(found['staged'])):
        return None
    judged = found.get('judged') or {}
    if judged.get('staged') != _signature(staged):
        if found.get('around') is None:
            try:
                found['around'] = _found_round(found, point)
            except (OSError, ValueError):
                return None     # the surfaces it was put into are gone
            _keep(session)
        try:
            place = _compared(found, staged, point)
        except (OSError, ValueError, RuntimeError):
            return None         # nor can a surface that does not read
        # Kept with the note: a page of a case opened again asks for it on
        # the thread the window runs on.
        judged = found['judged'] = {'staged': _signature(staged),
                                    'moved': bool(place.moved),
                                    'now': place.now}
        _keep(session)
    return Place(True, judged['moved'], found['around'], judged['now'],
                 bool(judged.get('stays')))


def _bodies_alone(around: list, skins: set) -> list:
    """*around* without the shells that *skins* close on their own."""
    return [shell for shell in around if not set(shell['ids']) <= skins]


def _compared(found: dict, staged, point) -> Place:
    bodies = bodies_of(staged)
    before, now = found['around'], bodies.around(point)
    known = {row[0] for row in found['staged']}
    left = {row[0] for row in staged}
    # An interface made since round a body is no new body round the point,
    # nor is a body gone with one taken back.
    made, gone = ({row[0] for row in rows if not row[1]} - others
                  for rows, others in ((staged, known),
                                       (found['staged'], left)))
    was, is_ = _bodies_alone(before, gone), _bodies_alone(now, made)
    skin = before and now and (was != before or is_ != now)
    same_shell = bool(skin) and math.isclose(
        before[0]['size'], now[0]['size'], rel_tol=1e-3)
    before, now = was, is_
    moved = not same_shell and not same_space(before, now) and (
        bool(now) or bodies.outside_all(point))
    if moved and now and not set(now[0]['ids']) & known:
        # A new body is round the point.
        if before:
            # The one it was in is gone: this may be that one, repaired,
            # combined or imported again.
            moved = bool(set(before[0]['ids']) & left)
        else:
            # A housing round everything there was closes the space the point
            # is in, and that stays the same space.
            others = bodies.bounds(now[0]['ids'])
            own_box = bodies.bounds(left - set(now[0]['ids']))
            moved = others is not None and not (
                np.all(own_box[0] <= others[0])
                and np.all(own_box[1] >= others[1]))
    return Place(True, moved, before, now)


# -- round a command --------------------------------------------------------- #

class Moment(NamedTuple):
    operation: str
    points: dict
    #: The regions of these keys are the program's own.
    owned: tuple
    #: The state of the list of staged surfaces, and the drawn walls.
    staged: tuple
    #: The command writes the case, and is no dry run.
    writes: bool
    #: DP-8141. The region whose point the command sets, if one is named.
    named: str | None = None


def _changes_geometry(operation: str) -> bool:
    return operation.startswith(('geometry.', 'history.'))


def _list_state(session) -> tuple:
    from foammesh.core.geometry import GeometryArtifactStore
    try:
        stat = GeometryArtifactStore(session.case_path).manifest_path.stat()
    except OSError:
        return ()
    return (stat.st_ino, stat.st_size, stat.st_mtime_ns,
            _signature(drawn_walls(session)))


def _begin(session, command, kind_of) -> Moment | None:
    """Before *command*. Nothing here may stop a command."""
    if getattr(session, 'read_only', False):
        return None
    _settle(session)
    seeds = points(session)
    note(session)
    owned = ()
    if seeds and command.operation in CARRIES:
        from .domain_operations import DomainOperations
        regions = session.state.db.getElements('region')
        key = DomainOperations()._own_default_region(session, regions)
        owned = () if key is None else (str(key),)
    session._region_places_moment = moment = Moment(
        command.operation, seeds, owned, _list_state(session),
        _may_write(session, command, kind_of), _names(command))
    return moment


def _names(command) -> str | None:
    """The region whose point *command* gives, the same one or another."""
    given = command.parameters or {}
    fields = given.get('fields')
    if (command.operation == 'regions.items.patch'
            and isinstance(fields, dict)
            and any(str(name).startswith('point') for name in fields)):
        return str(given.get('entity_id'))
    return None


def _set_by_hand(session, moment: Moment, result) -> None:
    """DP-8141. MEASURED: a point left in a body that was then removed kept
    its note, of the inside of that body, when the same figures were given
    again: the page went on warning, and a body built round it later was said
    by nobody and meshed inside."""
    if not moment.writes or not moment.operation.startswith(SETS):
        return
    session._region_places_moment = None                    # noted from here
    now = points(session)
    given = _set_since(session, moment)
    given.add(moment.named)
    if moment.operation == 'geometry.fluid_regions.apply':
        given.update(str(row.get('id')) for row in
                     (getattr(result, 'payload', None) or {}).get(
                         'regions') or ())
    said = False
    for key in given & set(now):
        before = _notes(session).get(_key(now[key])) or {}
        _anew(session, now[key], by_hand=True,
              placed=moment.points.get(key) != now[key])
        after = _notes(session)[_key(now[key])]
        said |= any(before.get(part) != after.get(part)
                    for part in ('by_hand', 'staged'))
    if said:
        to_be_saved(session)


def _set_since(session, moment: Moment) -> set:
    """The regions whose point somebody's command has set since it began."""
    if not moment.writes or not moment.operation.startswith(SETS):
        return set()
    return {key for key, point in points(session).items()
            if moment.points.get(key) != point}


def to_be_saved(session) -> None:
    """DP-8171. An answer at the same figures changes no setting, and it is
    saved with the settings: there is something to save."""
    changed = getattr(session.state.db, 'besideChanged', None)
    if changed is not None and not getattr(session, 'read_only', False):
        changed()
        session.state.bus.publish(Event.PROJECT_UNSAVED,
                                  case_id=str(session.case_path))


# -- with the steps of the history ------------------------------------------- #

def with_step(session) -> dict | None:
    """The notes as they are now, for a step of the history to keep."""
    notes = getattr(session, '_region_places', None)
    if notes is None:
        return None
    # DP-8161. Of several steps taken at once, those of the last one.
    back = getattr(session, '_region_places_back', None) or {}
    kept = {key: dict(found) for key, found in list(notes.items())}
    kept.update((key, dict(found)) for key, found in back.items()
                if not _one_stay(kept.get(key), found))
    return kept


def _one_stay(found, back) -> bool:
    """DP-8161. MEASURED: a point set in a duct, a cube brought round it, the
    point moved out and set there again. Undo of both settings left the note
    of the second one, made with the cube there: the page said nothing, and
    the run meshed the inside of the cube."""
    return bool(found) and found.get('stay') == back.get('stay')


def _on_disk(session) -> dict:
    try:
        notes = json.loads(_path(session).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return _respelt(notes, _HERE, str(session.case_path)) \
        if isinstance(notes, dict) else {}


#: The folder of the case, in the notes that are written: a copy of the
#: files is of another case.
_HERE = '<case>'


def _respelt(notes: dict, before: str, after: str) -> dict:
    return json.loads(json.dumps(notes).replace(
        json.dumps(before)[1:-1], json.dumps(after)[1:-1]))


def to_save(session) -> dict:
    """DP-8139. The notes, for the settings file to hold with the points."""
    notes = with_step(session)
    return _respelt(_on_disk(session) if notes is None else notes,
                    str(session.case_path), _HERE)


def of_here(session, notes: dict) -> dict:
    """What :func:`to_save` gave, in the folder the case is in now."""
    return _respelt(notes, _HERE, str(session.case_path))


def opened(session, notes: dict) -> None:
    """DP-8139. *notes* were saved with the points the case is opened with;
    those on the disk may be of a session that was not saved.

    DP-8169. MEASURED: the program's own point said theirs by a person, which
    changes no setting, and the program ended. There was no work to offer, and
    the note of the last save took the place of the person's. So what a case
    has beside its last save stays, once a close without saving has taken
    back what was declined (``SavedRecords``)."""
    kept = _on_disk(session)
    saved = notes = _respelt(notes, _HERE, str(session.case_path))
    records = getattr(session.state.db, 'savedRecords', None)
    notes = ({**notes, **kept} if records is not None and records.stands
             else {**kept, **notes})
    if any((notes.get(key) or {}).get('by_hand')
           and not (saved.get(key) or {}).get('by_hand')
           for key in map(_key, points(session).values())):
        to_be_saved(session)       # what a stopped session was told
    if notes != kept:
        session._region_places = notes
        _without_a_note(session, session._region_places)
        session._region_places_new = True


def recovered(session, records) -> None:
    """DP-8139. The points of a stopped session are back, and *records* are
    the notes it left, oldest first."""
    for notes in records:
        _notes(session).update(
            _respelt(notes, _HERE, str(session.case_path)))
    _keep(session)


def hand_back(session, kept: dict) -> None:
    """An Undo or a Redo brings back the settings the notes *kept* stood
    beside; the geometry follows, and then :func:`_settle` reads them."""
    session._region_places_back = kept


def _settle(session) -> None:
    """The notes that came back count again, except an answer given since, in
    the same stay of the point, with the geometry there is now. A point
    somebody has said theirs in that stay stays that person's."""
    if getattr(session, '_region_places_back', None) is None:
        return
    _notes(session).update(_counting(session))
    session._region_places_back = None
    _keep(session)


def _heard(session) -> dict:
    """The notes for a page that reads now, which may be before the end of
    the command it has heard of.

    DP-8320. MEASURED: a connected program moved a point away and back to
    figures that had a warning, and the page showed the warning again. What
    was noted of a point set by the command that runs is of an earlier stay.
    """
    notes = _counting(session)
    moment = getattr(session, '_region_places_moment', None)
    given = _set_since(session, moment) if moment is not None else ()
    if not given:
        return notes
    now = points(session)
    gone = {_key(now[key]) for key in given}
    return {key: found for key, found in notes.items() if key not in gone}


def _counting(session) -> dict:
    """The notes that count now: after an Undo or a Redo, with those it
    brought back.

    DP-8300. MEASURED: a page reads again when it hears of the step, and the
    notes came back only at the end of the command: Redo of an edit that had
    confirmed the point showed the warning of before it, and nothing read it
    again. Nothing is settled here, for the geometry may still follow.
    """
    notes = _notes(session)
    kept = getattr(session, '_region_places_back', None)
    if kept is None:
        return notes
    notes = dict(notes)
    staged = _signature(_now(session))
    for key, back in kept.items():
        found = notes.get(key) or {}
        if not _one_stay(found, back):
            notes[key] = dict(back)
            continue
        same = _signature(found['staged']) == staged
        notes[key] = {**(found if same else back), **(
            {'by_hand': True} if found.get('by_hand') or back.get('by_hand')
            else {})}
    return notes


def _carried(session, moment: Moment) -> None:
    if moment.operation in CARRIES:
        # A region taken along with its body is in the space it was in.
        changed = False
        for key, point in points(session).items():
            was = moment.points.get(key)
            if was is None or was == point:
                continue
            found = _notes(session).get(_key(was))
            if found is not None:
                _notes(session)[_key(point)] = {
                    **found, 'judged': None,
                    **({'own': True} if key in moment.owned else {})}
                changed = True
        if changed:
            _keep(session)


def _judge_all(session, seeds) -> bool:
    """Judged at the end of the command, so that a page need not wait."""
    return any([judge(session, point) is not None for point in seeds])


async def judge_all(session) -> bool:
    """Judge every region's point off the thread the window runs on; whether
    the geometry changed since one of them was set."""
    seeds = list(points(session).values())
    if not seeds:
        return False
    try:
        return await _beside(session, _judge_all, session, seeds,
                             points=seeds)
    except Exception:  # noqa: BLE001 - judged again when it is asked for
        logger.info('the places of the regions were not judged',
                    exc_info=True)
        return False


async def look_round(session, points) -> None:
    """The bodies round *points*, found off the thread the window runs on."""
    try:
        if points and _now(session):
            await _beside(session, staged_bodies(session).look_round, points,
                          points=points)
    except Exception:  # noqa: BLE001 - found when it is asked for
        logger.info('the bodies round the spaces were not found',
                    exc_info=True)


async def begin(session, command, kind_of) -> Moment | None:
    """*kind_of*: the kind of an operation, by its name."""
    try:
        moment = _begin(session, command, kind_of)
        if (moment is not None and _changes_geometry(command.operation)
                and _unseen(session)):
            seeds = list(points(session).values())
            await _beside(session, _look_round, session, seeds, points=seeds)
        return moment
    except Exception:  # noqa: BLE001 - a note, never a reason to stop
        logger.info('the places of the regions were not noted', exc_info=True)
        return None


async def end(session, moment: Moment | None, result=None) -> None:
    if moment is None:
        return
    try:
        _settle(session)
        _set_by_hand(session, moment, result)
        if moment.staged != _list_state(session):
            _carried(session, moment)
            seeds = list(points(session).values())
            await _beside(session, _judge_all, session, seeds, points=seeds)
        if moment.writes:
            _write(session)
    except Exception:  # noqa: BLE001 - said again when it is asked for
        logger.info('the places of the regions were not judged',
                    exc_info=True)


def begin_now(session, command, kind_of) -> Moment | None:
    """:func:`begin`, for a caller that cannot wait."""
    try:
        moment = _begin(session, command, kind_of)
        if (moment is not None and _changes_geometry(command.operation)
                and _unseen(session)):
            _look_round(session, list(points(session).values()))
        return moment
    except Exception:  # noqa: BLE001
        logger.info('the places of the regions were not noted', exc_info=True)
        return None


def end_now(session, moment: Moment | None, result=None) -> None:
    if moment is None:
        return
    try:
        _settle(session)
        _set_by_hand(session, moment, result)
        if moment.staged != _list_state(session):
            _carried(session, moment)
            _judge_all(session, list(points(session).values()))
        if moment.writes:
            _write(session)
    except Exception:  # noqa: BLE001
        logger.info('the places of the regions were not judged',
                    exc_info=True)


def _unseen(session) -> bool:
    return any((_notes(session).get(_key(point)) or {'around': ()})
               .get('around') is None for point in points(session).values())


__all__ = ['Bodies', 'Place', 'begin', 'begin_now', 'by_hand',
           'drawn_walls', 'end', 'end_now', 'files_of', 'hand_back',
           'judge', 'judge_all', 'look_round',
           'note', 'note_again', 'own', 'points', 'same_space', 'save',
           'staged_bodies', 'stays', 'surface_of', 'with_step']
