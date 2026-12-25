"""DP-8943. What the surfaces were before their solid was made a zone.

Rotating or porous zone gives the surfaces of a solid that lie inside the mesh
the role of the zone. When the solid is no longer a cell zone they get back
what they had: their role, purpose, mesh type and groups, and the interface
they were a side of. A surface whose role was changed since is left alone.

The record is kept with the steps of the history and saved with the settings
(``ProjectState.keep_with_steps``), and it is read after each commit, so the
volume dialog, the local API and the command line all give the same.
"""
from __future__ import annotations

import copy
import logging

from foammesh.core.facade.geometry_settle import GROUPS, MEANING

logger = logging.getLogger(__name__)

RELATIONS = 'surfaceRelations'
PAIRS = 'interfacePairs'
_FIELDS = MEANING + GROUPS


def _plain(value):
    return copy.deepcopy(getattr(value, 'value', value))


def _held(document) -> dict:
    """What :class:`ZoneRoles` keeps, of the whole *document*."""
    document = document or {}
    return {
        'surfaces': {
            str(key): {'patchUuid': str(row.get('patchUuid') or ''),
                       **{name: _plain(row.get(name)) for name in _FIELDS}}
            for key, row in (document.get('geometry') or {}).items()
            if str(getattr(row.get('gType'), 'value', row.get('gType')))
            == 'surface'},
        'relations': copy.deepcopy(dict(document.get(RELATIONS) or {})),
        'pairs': {str(key): _plain(row.get('enabled')) for key, row in (
            document.get(PAIRS) or {}).items()}}


class ZoneRoles:
    def __init__(self):
        #: ``{volume key: {'surfaces': {key: [before, after]},
        #: 'removed': {relation key: row}, 'added': [relation key],
        #: 'pairs': {key: enabled}}}``
        self._zones: dict = {}

    # -- kept with the steps ------------------------------------------------ #

    def rows(self) -> dict:
        return copy.deepcopy(self._zones)

    def hand_back(self, rows) -> None:
        self._zones = copy.deepcopy(rows) if isinstance(rows, dict) else {}

    def recovered(self, kept) -> None:
        self.hand_back(kept[-1])

    # -- a zone is made ----------------------------------------------------- #

    held = staticmethod(_held)

    def made(self, volume, before, after) -> None:
        """*volume* was made a zone: :func:`_held` *before* and *after* it.

        A zone made again (of another kind) is :meth:`undone` first.
        """
        relations, now = before['relations'], after['relations']
        self._zones[str(volume)] = {
            'surfaces': {
                key: [before['surfaces'][key], row]
                for key, row in after['surfaces'].items()
                if key in before['surfaces']
                and not self._is(before['surfaces'][key], row)},
            'removed': {key: row for key, row in relations.items()
                        if key not in now},
            # DP-8960. An interface with another solid that was made sliding.
            'changed': {key: [row, now[key]]
                        for key, row in relations.items()
                        if key in now and self._kind(now[key])
                        != self._kind(row)},
            'added': [key for key in now if key not in relations],
            'pairs': {key: value for key, value in before['pairs'].items()
                      if after['pairs'].get(key) != value}}

    def undone(self, data, volume) -> None:
        """Give back, in the working copy *data*, what *volume* was before it
        was made a zone."""
        record = self._zones.get(str(volume))
        if record:
            self._write_back(data, record)

    @staticmethod
    def _kind(relation) -> str:
        return str(_plain(relation.get('kind')) or '')

    @staticmethod
    def _is(row, other) -> bool:
        return all(row.get(name) == other.get(name)
                   for name in ('patchUuid', *MEANING))

    # -- and is one no longer ----------------------------------------------- #

    def after_commit(self, db) -> None:
        if not self._zones:
            return
        try:
            geometry = db.data().get('geometry') or {}
            ended = [key for key in self._zones if str(getattr(
                (geometry.get(key) or {}).get('cfdType'), 'value',
                (geometry.get(key) or {}).get('cfdType'))) != 'cellZone']
            for key in ended:
                record = self._zones.pop(key)
                if key in geometry:
                    self._give_back(db, record)
        except Exception:                                   # noqa: BLE001
            logger.warning('the surfaces of a solid that is no zone any more '
                           'did not get their roles back', exc_info=True)

    def _give_back(self, db, record) -> None:
        data = db.checkout()
        self._write_back(data, record)
        if data.isChanged():
            db.commit(data)

    def _write_back(self, data, record) -> None:
        document = data.data()
        now = _held(document)
        groups = {'castellationGroup': (document.get('castellation') or {})
                  .get('refinementSurfaces') or {}}
        layers = (document.get('addLayers') or {}).get('layers') or {}
        groups.update(layerGroup=layers, slaveLayerGroup=layers)
        given = set()
        for key, (was, made) in record['surfaces'].items():
            held = now['surfaces'].get(key)
            if held is None or not self._is(held, made):
                continue
            given.add(key)
            for name in MEANING:
                if held[name] != was[name]:
                    data.setValue(f'geometry/{key}/{name}', was[name])
            for name in GROUPS:
                if (held[name] == made[name] != was[name]
                        and (was[name] is None
                             or str(was[name]) in groups[name])):
                    data.setValue(f'geometry/{key}/{name}', was[name])
        for key in record['added']:
            row = now['relations'].get(key)
            if row is not None and self._sides(row) <= given:
                data.removeElement(RELATIONS, key)
        for key, (was, made) in record.get('changed', {}).items():
            row = now['relations'].get(key)
            if row is not None and self._kind(row) == self._kind(made) \
                    and self._sides(row) <= given:
                for name, value in was.items():
                    if _plain(row.get(name)) != _plain(value):
                        data.setValue(f'{RELATIONS}/{key}/{name}',
                                      _plain(value))
        for key, row in record['removed'].items():
            if key in now['relations'] or not self._sides(row) <= {
                    side for side in now['surfaces']
                    if side in given or side not in record['surfaces']}:
                continue
            element = data.newElement(RELATIONS)
            for name, value in row.items():
                element.setValue(name, _plain(value))
            data.addElement(RELATIONS, element, key)
        for key, enabled in record['pairs'].items():
            if key in now['pairs']:
                data.setValue(f'{PAIRS}/{key}/enabled', enabled)

    @staticmethod
    def _sides(row) -> set:
        return {str(row[name]) for name in ('ownerSurface',
                                            'neighbourSurface')
                if row.get(name) not in (None, '')}
