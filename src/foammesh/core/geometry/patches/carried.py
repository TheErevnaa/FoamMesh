#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""The boundaries of geometry files in a file made from them.

DP-7415, DP-7418. Combining two files, and taking one apart into its separate
bodies, wrote the triangles and no patch records: faces of both files that had
the same number became one surface, and every name was gone. The new file gets
a record here for each boundary it holds a triangle of.
"""
from __future__ import annotations

import re
from typing import Iterable, Mapping
from uuid import uuid4

from .cad_faces import references
from .manifest import members_of, merged_uuid, records

#: The field of a record (a patch's ``source_ref``, a region) that says which
#: record of the old file it was.
CARRIED = 'carried_from'
_WORD = re.compile(r'[^A-Za-z0-9_]+')
_OWN_NUMBER = re.compile(r'face\d+')
#: Of a CAD face: where it was in the solid, which the new file does not have.
_SOLID_ONLY = ('feature_angle_deg', 'split_from', 'beside')


def _free(name: str, taken: set, other: str = '') -> str:
    """*name*, or *other*, or *name* with the first number that is free."""
    found, number = name, 1
    if found in taken and other and other not in taken:
        found = other
    while found in taken:
        found, number = f'{name}_{number}', number + 1
    taken.add(found)
    return found


class Carrier:
    """Collects the surfaces of one new file, part by part.

    *taken* are the boundary names of the files that stay. *used* holds the
    records that already have an heir: with ``keep=True`` the first heir of a
    boundary is that boundary, uuid and all. *names* is the name the surface
    list has for a patch uuid, used where two boundaries have the same one.
    """

    def __init__(self, *, keep: bool = False, taken: Iterable[str] = (),
                 used: set | None = None,
                 names: Mapping[str, str] | None = None):
        self.keep = keep
        self.taken = set(taken)
        self.used = set() if used is None else used
        self.names = dict(names or {})
        self.solids: dict[int, str] = {}
        self.patches: list[dict] = []
        self.regions: list[dict] = []
        self.whole = True

    def add(self, entry: Mapping, polydata, solid_names: Mapping[int, str]):
        """A copy of *polydata* numbered for the new file."""
        import numpy as np
        from vtkmodules.util.numpy_support import vtk_to_numpy
        from vtkmodules.vtkCommonCore import vtkIntArray
        from vtkmodules.vtkCommonDataModel import vtkPolyData
        from vtkmodules.vtkFiltersCore import vtkFeatureEdges

        from ..cad.surface_split import FACE_ID_ARRAY

        out = vtkPolyData()
        out.ShallowCopy(polydata)
        count = polydata.GetNumberOfCells()
        array = polydata.GetCellData().GetArray(FACE_ID_ARRAY)
        ids = (np.zeros(count, dtype=int) if array is None
               else np.array(vtk_to_numpy(array), dtype=int).reshape(-1))
        held = [int(face) for face in np.unique(ids)]
        by_name = {str(name): face for face, name in solid_names.items()
                   if face in held}
        number = {}
        for face in held:
            number[face] = len(self.solids)
            word = _WORD.sub('_', str(solid_names.get(face) or '')).strip('_')
            if not word or _OWN_NUMBER.fullmatch(word):
                word = f'face{number[face]}'
            self.solids[number[face]] = _free(word, set(self.solids.values()))
        self._records(entry, held, by_name, number)

        tags = vtkIntArray()
        tags.SetName(FACE_ID_ARRAY)
        tags.SetNumberOfTuples(count)
        for cell, face in enumerate(ids):
            tags.SetValue(cell, number[int(face)])
        for index in reversed(range(out.GetCellData().GetNumberOfArrays())):
            out.GetCellData().RemoveArray(index)
        out.GetCellData().AddArray(tags)
        edges = vtkFeatureEdges()
        edges.SetInputData(out)
        edges.BoundaryEdgesOn()
        edges.NonManifoldEdgesOff()
        edges.FeatureEdgesOff()
        edges.ManifoldEdgesOff()
        edges.Update()
        self.whole &= edges.GetOutput().GetNumberOfCells() == 0
        return out

    def _records(self, entry, held, by_name, number) -> None:
        from ..store import GeometryArtifactStore

        current = [item for item in records(dict(entry))
                   if not item.get('no_faces')]
        alone = len(current) == 1 and not current[0].get('members')
        now: dict[str, list] = {}
        left = set(held)
        for record in current:
            members, token = [], str(record.get('patch_uuid') or '')
            for member in members_of(record):
                said = [str(ref['original_name']) for ref in references(member)
                        if ref.get('original_name')]
                faces = [by_name[name] for name in said if name in by_name]
                face = GeometryArtifactStore._face_number(member)
                if not faces and face in held:
                    faces = [face]
                if alone:
                    faces = list(held)
                if not faces:
                    continue
                left -= set(faces)
                members.append(self._member(member, faces, number, token))
            if not members:
                continue
            made = {**members[0]}
            if record.get('members'):
                made = {
                    'patch_uuid': (token if self._first(token) else
                                   merged_uuid(item['patch_uuid']
                                               for item in members)),
                    'members': members,
                    'source_ref': dict(members[0]['source_ref']),
                    'source_refs': [dict(ref) for item in members
                                    for ref in references(item)]}
            made['name'] = _free(str(record.get('name')), self.taken,
                                 self.names.get(token, ''))
            self.patches.append(made)
            for old in (token, *(str(item.get('patch_uuid'))
                                 for item in members_of(record))):
                now.setdefault(old, []).append(made['patch_uuid'])
            for item in members:
                now.setdefault(item['patch_uuid'], []).append(
                    item['patch_uuid'])
        for face in sorted(left):
            solid = self.solids[number[face]]
            self.patches.append({
                'patch_uuid': str(uuid4()), 'name': _free(solid, self.taken),
                'source_ref': {'file': None, 'body_index': 0,
                               'face_index': number[face],
                               'original_name': solid}})
        self._regions(entry, now)

    def _first(self, token: str) -> bool:
        """Whether the old boundary *token* itself goes into this file."""
        if not self.keep or not token or token in self.used:
            return False
        self.used.add(token)
        return True

    def _member(self, member, faces, number, token) -> dict:
        old = str(member.get('patch_uuid') or '')
        base = {key: value for key, value
                in (member.get('source_ref') or {}).items()
                if key not in _SOLID_ONLY}
        refs = [{**base, 'body_index': 0, 'face_index': number[face],
                 'original_name': self.solids[number[face]],
                 CARRIED: token} for face in faces]
        return {'patch_uuid': old if self._first(old) else str(uuid4()),
                'name': member.get('name'), 'source_ref': refs[0],
                **({'source_refs': refs} if len(refs) > 1 else {})}

    def _regions(self, entry, now) -> None:
        listed = list(entry.get('regions') or ()) or [{
            'name': entry.get('name'), 'region_type': 'fluid',
            'boundary_patch_uuids': list(now)}]
        names = {str(item.get('name')) for item in self.regions}
        for region in listed:
            faces = list(dict.fromkeys(
                new for old in region.get('boundary_patch_uuids') or ()
                for new in now.get(str(old), ())))
            if not faces:
                continue
            old = str(region.get('region_uuid') or '')
            self.regions.append({
                **region,
                'region_uuid': old if self._first(old) else str(uuid4()),
                'name': _free(str(region.get('name')), names),
                'source_ref': {**(region.get('source_ref') or {}),
                               'solid_index': len(self.regions)},
                'boundary_patch_uuids': faces,
                **({CARRIED: old} if old else {})})

    def bodies(self, name: str) -> list[dict]:
        """The regions: each part's own, or one where the parts are open.

        An open part encloses nothing by itself, so what several of them
        enclose is one body.
        """
        if self.whole or len(self.regions) < 2:
            return self.regions
        return [{**self.regions[0], 'name': name, 'boundary_patch_uuids':
                 list(dict.fromkeys(
                     token for region in self.regions
                     for token in region['boundary_patch_uuids']))}]
