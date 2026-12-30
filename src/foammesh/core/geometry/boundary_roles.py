#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Which boundaries grow layers, decided once from the role each one has.

Plan 32 W4: *default layer targets from boundary roles*, and §4.5's
"highlight selected walls and exclude known inlet/outlet/symmetry surfaces by
default". The product already knows the role of every boundary -- it is the
``BoundaryCategory`` the Geometry step authors, carried on each prepared
group and re-read from the patch name by
:func:`~foammesh.core.geometry.patches.ops.boundary_category_for_name`. What
was missing was anything that turned that knowledge into the layer targets,
so the answer was typed again by hand on every case.

MEASURED at HEAD d15414db, with layers enabled and nothing selected:

* Gmsh grew layers on **everything**. ``core/gmsh/layers.py`` reads an empty
  ``patches`` as ``SCOPE = 'all_boundary_surfaces'``, so the inlet and the
  outlet carried prisms across the flow face.
* snappy grew layers on **nothing**. ``case_builder._layer_surfaces`` builds
  ``addLayersControls { layers { } }`` out of the layer groups alone, and a
  case with no group writes an empty sub-dictionary; v13 reads that as a
  request for nothing and exits zero (DP-112).

Two engines, two opposite wrong answers, from one fact neither of them asked
for. The rule lives here, once, and both layers pages read it rather than
deriving a second opinion about it.

The sentence a page shows is here too, for the same reason: the two pages
have to name the defaulted targets in the same words, and the words follow
the rule that chose them.
"""
from __future__ import annotations

import re
from typing import Iterable, Mapping, Sequence

from foammesh.core.quantities import (
    agreeing, count_text, names_text, names_tip)

from .patches.ops import BOUNDARY_CATEGORIES

#: The roles that grow boundary layers when nothing was chosen by hand. A
#: wall is where the boundary layer of the flow is; every other role in
#: ``BOUNDARY_CATEGORIES`` is a place a prism cell would sit across the flow
#: (inlet, outlet, far_field), across a plane of symmetry (symmetry, wedge),
#: or on a face that is not a boundary of this volume at all (interface).
LAYER_ROLES = ('wall',)

#: The roles a default selection deliberately leaves flat. Kept explicit so a
#: new category added to ``BoundaryCategory`` shows up as a decision to make
#: rather than silently joining or missing the default.
FLAT_ROLES = tuple(role for role in BOUNDARY_CATEGORIES
                   if role not in LAYER_ROLES)

#: The role of a boundary nothing has classified. It is NOT ``wall``: a
#: boundary whose role nobody stated must not be handed layers on a guess.
UNKNOWN_ROLE = 'unclassified'


#: Plan 49 SR7 (DP-5789). Surface roles that are no boundary of the volume a
#: layer would grow from: an internal face, a blocking baffle and a region
#: interface. Shared with the Gmsh route
#: (``core/gmsh/execution.role_surface_categories``).
NOT_A_WALL_ROLES = ('internalFace', 'blockingBaffle', 'jumpSurface',
                    'regionInterfaceConformal', 'regionInterfaceNonConformal')

#: DP-7873. Those that are a surface inside the model: a sheet in a volume,
#: or the face two bodies share.
INSIDE_ROLES = ('internalFace', 'blockingBaffle', 'jumpSurface')

#: The authored mesh patch types that are a category of their own, whatever
#: the stored purpose says.
TYPED_CATEGORIES = {'symmetry': 'symmetry', 'symmetryplane': 'symmetry',
                    'empty': 'empty', 'wedge': 'wedge'}


def role_category(category='', role='', mesh_patch_type='') -> str:
    """The category a surface's authored role and mesh type make it.

    Plan 49 SR7 (DP-5789): a surface that is not an external boundary is an
    ``interface`` (never a wall to grow layers on), an authored symmetry,
    empty or wedge patch is that category, and otherwise the stored
    *category* stands.
    """
    if str(role or '') in NOT_A_WALL_ROLES:
        return 'interface'
    typed = TYPED_CATEGORIES.get(str(mesh_patch_type or '').strip().lower())
    if typed:
        return typed
    return str(category or '')


def boundary_role(name, category='') -> str:
    """The engine-neutral role of one boundary.

    The stored category wins whenever it says something. Plan 49 SR7
    (DP-5789): an absent or ``unclassified`` category stays ``unclassified``.
    The name is never read -- renaming ``wall_bore`` to ``inlet_bore`` must
    not change where layers grow; the name is read only once, by the load
    migration, as a purpose flagged for review (``db/surface_intent``).
    """
    del name
    token = str(getattr(category, 'value', category) or '')
    token = token.strip().lower().split('.')[-1]
    if token and token in set(BOUNDARY_CATEGORIES):
        return token
    return UNKNOWN_ROLE


def _pair(entry) -> tuple[str, str]:
    """``(name, category)`` out of whatever shape the caller holds."""
    if isinstance(entry, Mapping):
        name = (entry.get('solver_name') or entry.get('display_name')
                or entry.get('name') or '')
        category = str(entry.get('category') or '')
        intent = entry.get('intent')
        if isinstance(intent, Mapping) and                 str(intent.get('state') or 'valid') == 'valid':
            category = role_category(category, intent.get('role'),
                                     intent.get('mesh_patch_type'))
            # DP-6125. A face that is one side of a periodic pair is joined
            # to its partner, not a wall: layers grown on it would stop at a
            # cut the other side does not have.
            if any(isinstance(item, Mapping)
                   and str(item.get('kind') or '') == 'periodic'
                   for item in intent.get('relations') or ()):
                category = 'interface'
        return str(name).strip(), category
    if isinstance(entry, (tuple, list)) and entry:
        category = entry[1] if len(entry) > 1 else ''
        return str(entry[0]).strip(), str(category or '')
    return str(entry or '').strip(), ''


def boundaries_from_manifest(manifest) -> tuple[tuple[str, str], ...]:
    """``(name, category)`` for each group of a prepared group manifest."""
    groups = (manifest or {}).get('groups') if isinstance(manifest, Mapping) \
        else None
    result, seen = [], set()
    for group in groups or ():
        name, category = _pair(group)
        if not name or name in seen:
            continue
        seen.add(name)
        result.append((name, category))
    return tuple(result)


def inside_surfaces(manifest) -> dict[str, str]:
    """Name -> what it is, for each surface inside the model (DP-7873).

    What it is: the role, or for a jump surface its kind (fan or porous).
    """
    groups = (manifest or {}).get('groups') if isinstance(manifest, Mapping) \
        else None
    found = {}
    for group in groups or ():
        intent = group.get('intent') if isinstance(group, Mapping) else None
        if (isinstance(intent, Mapping)
                and str(intent.get('state') or 'valid') == 'valid'
                and intent.get('role') in INSIDE_ROLES):
            found.setdefault(_pair(group)[0], str(
                intent.get('jump_kind') or intent['role']))
    return found


def default_layer_targets(boundaries: Iterable) -> tuple[str, ...]:
    """The boundaries layers grow on when nothing was chosen by hand.

    *boundaries* is any iterable of ``(name, category)`` pairs, of prepared
    group mappings, or of bare names. Order is kept: a page that lists its
    patches in prepared order proposes them in that order.
    """
    targets, seen = [], set()
    for entry in boundaries:
        name, category = _pair(entry)
        if not name or name in seen:
            continue
        seen.add(name)
        if boundary_role(name, category) in LAYER_ROLES:
            targets.append(name)
    return tuple(targets)


def flat_boundaries(boundaries: Iterable) -> tuple[str, ...]:
    """The boundaries the default deliberately leaves without layers."""
    targets = set(default_layer_targets(boundaries))
    names, seen = [], set()
    for entry in boundaries:
        name, _category = _pair(entry)
        if not name or name in seen or name in targets:
            continue
        seen.add(name)
        names.append(name)
    return tuple(names)


def only_walls_sentence(boundaries: Iterable) -> str:
    """What a page says of a closed model with no opening, or ``''``.

    For a flow inside the model: a pipe whose ends nobody named goes out with
    walls alone. A face between two parts is no boundary and is not counted.
    """
    roles = {}
    for entry in boundaries:
        name, category = _pair(entry)
        role = boundary_role(name, category)
        if name and role != 'interface':
            roles.setdefault(name, role)
    if not roles or set(roles.values()) != {'wall'}:
        return ''
    said = ('The only boundary is a wall' if len(roles) == 1
            else f'All {len(roles)} boundaries are walls')
    return f'{said}: the flow has no inlet and no outlet.'


def mesh_boundaries(patches: Iterable[Mapping]) -> tuple[tuple[str, str], ...]:
    """``(name, role)`` of the patches of a written mesh that hold faces.

    A wall is known by its type; what joins two parts or two processors is
    ``interface``, and any other type is an opening or a plane of symmetry.
    """
    result = []
    for patch in patches:
        kind = str(patch.get('type') or '').strip().lower()
        if patch.get('nFaces') == 0:
            continue
        if kind.startswith(('mapped', 'cyclic', 'nonconformal', 'processor',
                            'internal')):
            role = 'interface'
        else:
            role = 'wall' if kind == 'wall' else UNKNOWN_ROLE
        result.append((str(patch.get('name') or ''), role))
    return tuple(result)


def default_layer_pattern(names: Sequence[str]) -> str:
    """The ``addLayersControls/layers`` key that selects exactly *names*.

    ``layerParameters.C:265-282`` turns a quoted key into a ``wordRe`` and
    ``Foam::regExp::match`` requires the expression to consume the whole patch
    name, so an alternation of the escaped names selects those names and
    nothing that merely starts with one of them. The writer quotes it; see
    ``core/layer_patterns.quoted_key``.
    """
    return '|'.join(re.escape(str(name)) for name in names if str(name))


def defaulted_targets_sentence(targets: Sequence[str],
                               flat: Sequence[str] = (),
                               outer: Sequence[str] = ()) -> str:
    """What a layers page says about targets it chose rather than was given.

    Plan 32 W4 asks for the defaulted targets to be highlighted. A colour is
    not a statement, so the mark is this sentence, naming every boundary the
    role rule picked and every boundary it left flat: the first of them and
    how many there are, where they are many (DP-8543). *outer*: the sides of
    the outer domain that are walls and are not among them (DP-9565).
    """
    if not targets:
        return ''
    named = names_text(targets)
    if names_tip(targets):
        named = count_text(len(targets), 'wall') + ', ' + named
    text = ('Nothing was chosen, so the wall boundaries are the default and '
            'have been saved for this case: %s.' % named)
    if flat:
        text += ' %s %s no layers, because %s role is not wall.' % (
            names_text(flat), agreeing(len(flat), 'grows', 'grow'),
            agreeing(len(flat), 'its', 'their'))
    if outer:
        text += (' %s, %s of the outer domain, %s no layers either; add the '
                 'name to a group here to grow them there.' % (
                     names_text(outer),
                     agreeing(len(outer), 'a wall side', 'wall sides'),
                     agreeing(len(outer), 'grows', 'grow')))
    return text
