"""DP-8982. Which sides of the model say how much room its layers have.

An automatic first layer takes no more than a share of the model's shortest
side (DP-8971): in a slim pipe the layers of opposite walls meet. Of a section
drawn 1 mm thick that side is the thickness of the drawing: the front and the
back grow no layer, and the layers of the aerofoil between them lie in the
section. Such a side does not count. No Qt.
"""
from __future__ import annotations

import logging
import re
from functools import lru_cache

import numpy as np

logger = logging.getLogger(__name__)

#: The least share of the walls with layers that faces a side which counts.
FACING = 0.05
#: How thick a flat surface is at most, and how far it lies at most from the
#: end of the model, of the extent of the model.
FLAT = 0.01


def sides(case_path, layers) -> tuple | None:
    """The axes (0, 1, 2) along which walls with layers face each other, or
    ``None`` where that cannot be told, and every side counts.

    *layers* holds ``patchMode`` and ``patches`` as they are stored. The page
    and the run both ask here, so they come to one height.
    """
    if not case_path:
        return None
    try:
        from .execution import geometry_build_steps

        if steps := geometry_build_steps(case_path):
            return _of_a_build(case_path, layers, steps)
        return _of_the_import(case_path, layers)
    except Exception:                                       # noqa: BLE001
        logger.info('the walls with layers could not be read', exc_info=True)
        return None


def _with_layers(layers, categories) -> set:
    """The names in *categories* a layer grows on."""
    from .layer_targets import patch_names, resolve_layer_patches

    layers = dict(layers or {})
    mode, patches = layers.get('patchMode'), patch_names(layers.get('patches'))
    if not mode and not patches:
        mode = 'all_eligible_walls'     # as `layers._patch_mode` reads it
    return set(resolve_layer_patches(
        getattr(mode, 'value', mode), patches, categories.items()))


def names_nothing_has(layers, case_path, names) -> str:
    """DP-9470. The sentence on the walls chosen by a name no boundary has,
    or ``''``; *names* is ``{id: (name shown, name written)}`` of the
    boundaries. A wall a geometry build replaced has a sentence of its own.
    """
    from foammesh.core.quantities import names_text
    from .geometry_build import load_replaced, model_surfaces
    from .layer_targets import MODE_ALL_WALLS, normalise_mode, patch_names
    from .layers import _plain, stacks_from_text

    chosen = [str(row.get('patch') or '').strip()
              for row in stacks_from_text(layers.get('stacks'))]
    ticked = patch_names(layers.get('patches'))
    mode = layers.get('patchMode')
    if normalise_mode(getattr(mode, 'value', mode)) != MODE_ALL_WALLS:
        chosen = [*ticked, *chosen]
    if not any(chosen) or not names:
        return ''
    written = list(dict.fromkeys(pair[1] for pair in names.values()))
    now, known, made = model_surfaces(case_path)
    there = {*written, *(pair[0] for pair in names.values()), *now.values(),
             *known, *made, *load_replaced(case_path)}
    there |= {f'{name}_slave' for name in there}
    there = {_plain(name) for name in there}
    # `face_3` is what a run calls a surface without a name of its own.
    missing = list(dict.fromkeys(
        name for name in chosen if name and _plain(name) not in there
        and not re.fullmatch(r'face\d+', _plain(name))))
    if not missing:
        return ''
    own = list(dict.fromkeys((*map(lambda name: now.get(name, name), written),
                              *made)))
    shown = ', '.join(own[:8]) + (
        f' and {len(own) - 8} more' if len(own) > 8 else '')
    return (f'Layers are asked for on {names_text(missing)}, and no boundary '
            f'of the case has {"that name" if len(missing) == 1 else "those names"}'
            ', so no layers are grown there. The boundaries of the geometry '
            f'are {shown}. Choose the walls again on the Layers page.')


def _prepared_categories(case_path) -> dict:
    from foammesh.core.geometry.boundary_roles import (
        boundaries_from_manifest, inside_surfaces)
    from foammesh.core.sizing.staging import staged_groups

    manifest = {'groups': list(staged_groups(case_path).values())}
    return {**dict(boundaries_from_manifest(manifest)),
            **dict.fromkeys(inside_surfaces(manifest), 'interface')}


def _of_the_import(case_path, layers) -> tuple | None:
    """Told by where the prepared triangles of those walls face."""
    from foammesh.core.sizing.staging import LARGE_BYTES, prepared_surfaces

    signature, size = prepared_surfaces(case_path)
    if not signature or size > LARGE_BYTES:
        return None                     # seconds to read (DP-7973)
    facing = _facing(str(case_path), signature)
    walls = _with_layers(layers, _prepared_categories(case_path))
    if not walls or not walls <= set(facing):
        return None
    total = sum(np.asarray(facing[name]) for name in walls)
    return tuple(axis for axis in range(3)
                 if total[axis] >= FACING * total[3])


@lru_cache(maxsize=4)
def _facing(case_path, _signature) -> dict:
    """``{surface: (area seen along x, y and z, area)}`` as prepared."""
    from foammesh.core.sizing.staging import (
        _safe, _unique, prepared_sources, read_stl_solids, staged_groups)

    groups, taken, found = staged_groups(case_path), set(), {}
    for display, path in prepared_sources(case_path)[0]:
        solids = read_stl_solids(path)
        for solid, triangles in solids:
            staged = _unique(_safe(display if len(solids) == 1 else solid),
                             taken)
            group = groups.get(staged) or {}
            name = str(group.get('solver_name') or group.get('name')
                       or staged).strip()
            half = np.cross(triangles[:, 1] - triangles[:, 0],
                            triangles[:, 2] - triangles[:, 0]) / 2
            seen = [*np.abs(half).sum(axis=0),
                    np.linalg.norm(half, axis=1).sum()]
            found[name] = tuple(np.add(found.get(name, (0.0,) * 4), seen))
    return found


def _of_a_build(case_path, layers, steps) -> tuple | None:
    """Told by the box kept of each surface of a model Build solid made."""
    from . import geometry_build
    from .execution import _ONE_CELL_THICK

    _now, categories, _made = geometry_build.model_surfaces(
        case_path, _prepared_categories(case_path))
    if (set(categories.values()) & {'empty', 'wedge'}
            or {step['kind'] for step in steps} & set(_ONE_CELL_THICK)):
        return ()                       # grown in the plane (DP-5718)
    rows = geometry_build.built_surface_rows(case_path)
    if not rows or not all(row.get('box') for row in rows):
        return None
    layers = dict(layers or {})
    from .layer_targets import patch_names
    layers['patches'] = geometry_build.followed_selection(
        case_path, patch_names(layers.get('patches')), set(categories))
    walls = _with_layers(layers, categories)
    if not walls or not walls <= set(categories):
        return None
    boxes = np.array([row['box'] for row in rows], float).reshape(-1, 2, 3)
    grown = np.array([row['name'] in walls for row in rows])
    low, high = boxes[:, 0].min(axis=0), boxes[:, 1].max(axis=0)
    near = FLAT * (high - low)
    found = []
    for axis in range(3):
        def closed(end) -> bool:
            """Whether only flat surfaces without a layer lie at *end*."""
            there = np.all(np.abs(boxes[:, :, axis] - end) <= near[axis],
                           axis=1)
            return bool(there.any() and not (there & grown).any())
        if not (closed(low[axis]) and closed(high[axis])):
            found.append(axis)
    return tuple(found)
