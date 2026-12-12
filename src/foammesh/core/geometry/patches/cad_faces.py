#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Which faces of the stored solid each patch of a CAD entry covers.

A CAD face's number is its place in one walk over the whole shape. The
surface artifact names its solids by it (``face<N>``), and that name is how
the snappy dictionary, the Gmsh job and the viewport find a patch's
triangles. A CAD repair builds the shape anew and can number its faces
differently, so the numbers belong to a revision while the patches belong to
the entry: :func:`bind` gives the patches the numbers of one revision.

A patch whose faces a repair took away (``no_faces``) stays in the entry,
because going back to an earlier revision gives its faces back; until then it
is a boundary of nothing and no reader lists it.
"""
from __future__ import annotations

import re

FACE_NAME = re.compile(r'^face(\d+)$')

#: What :func:`numbered` writes on a ``source_ref``.
_NUMBER_KEYS = ('original_name', 'gmsh_index', 'gmsh_reads')


def numbered(reference: dict, face: int | None, gmsh: dict | None = None) -> dict:
    """*reference* naming CAD face *face*, or no face for ``None``.

    *gmsh* is the entry's ``gmsh_faces``: the place Gmsh counts a face at,
    and whether it reads it, for the faces where that is not *face* itself
    (``cad_importer.gmsh_numbers``).
    """
    ref = {key: value for key, value in (reference or {}).items()
           if key not in _NUMBER_KEYS}
    if face is None:
        return ref
    ref['original_name'] = f'face{int(face)}'
    place, read = (gmsh or {}).get(str(face)) or (face, True)
    if place != face:
        ref['gmsh_index'] = int(place)
    if not read:
        ref['gmsh_reads'] = False
    return ref


def references(record: dict) -> list[dict]:
    """The ``source_ref`` of every sub-surface *record* covers now."""
    if record.get('no_faces'):
        return []
    return [dict(item) for item in record.get('source_refs')
            or [record.get('source_ref') or {}]]


def _members(entry: dict) -> list[dict]:
    return [member for patch in entry.get('patches') or ()
            for member in patch.get('members') or [patch]]


def patch_faces(entry: dict) -> dict | None:
    """``{patch uuid: [face numbers]}`` of the entry's patches as they stand.

    ``None`` when a patch does not say which face it is, which a record from
    a tessellation and a model with unequal face counts does not.
    """
    table = {}
    for member in _members(entry):
        faces = []
        for ref in references(member):
            match = FACE_NAME.match(str(ref.get('original_name') or ''))
            number = int(match.group(1)) if match else member.get('face_order')
            if number is None:
                return None
            faces.append(int(number))
        table[str(member.get('patch_uuid'))] = faces
    return table


def bind(patches, table: dict, gmsh: dict | None = None) -> list[dict]:
    """*patches* naming the faces *table* gives them.

    A patch *table* does not mention is left as it is.
    """
    def moved(record: dict) -> dict:
        faces = table.get(str(record.get('patch_uuid')))
        if faces is None:
            return dict(record)
        out = {key: value for key, value in record.items()
               if key not in ('source_refs', 'face_order', 'no_faces')}
        refs = [numbered(record.get('source_ref'), face, gmsh)
                for face in faces]
        out['source_ref'] = (refs[0] if refs
                             else numbered(record.get('source_ref'), None))
        if faces:
            out['face_order'] = int(faces[0])
        else:
            out['no_faces'] = True
        if len(refs) > 1:
            out['source_refs'] = refs
        return out

    bound = []
    for patch in patches or ():
        if not patch.get('members'):
            bound.append(moved(patch))
            continue
        members = [moved(member) for member in patch['members']]
        refs = [ref for member in members for ref in references(member)]
        out = {**{key: value for key, value in patch.items()
                  if key != 'no_faces'},
               'members': members, 'source_refs': refs}
        # A merged boundary's own reference is its first member's, beside
        # what was recorded on the boundary itself.
        own = {key: value for key, value in (patch.get('source_ref')
                                             or {}).items()
               if key not in _NUMBER_KEYS}
        out['source_ref'] = {**own, **{key: refs[0][key] for key in _NUMBER_KEYS
                                       if refs and key in refs[0]}}
        if not refs:
            out['no_faces'] = True
        bound.append(out)
    return bound


def created(assigned: list[dict], patches, new_uuid, gmsh: dict | None = None
            ) -> list[dict]:
    """A patch record for each face a repair added, under the preview's name."""
    taken = {str(patch.get('name')) for patch in patches or ()}
    records = []
    for item in assigned or ():
        stem = name = str(item.get('assigned_patch') or 'repair_fill')
        count = 1
        while name in taken:
            count += 1
            name = f'{stem}_{count}'
        taken.add(name)
        face = int(item['new_face_id'])
        records.append({'patch_uuid': str(new_uuid()), 'name': name,
                        'source_ref': numbered({}, face, gmsh),
                        'face_order': face})
    return records
