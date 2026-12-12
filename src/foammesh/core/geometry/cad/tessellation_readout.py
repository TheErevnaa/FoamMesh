#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Plan 54 T2/T3: how fine a CAD import's facets are, against snappy's cells.

Pure: it reads the geometry store's entries and two numbers the mesher
gives (the base cell, and each surface's deepest refinement level), and
needs no OCCT. Per CAD entry it answers

* the triangles, the deflection asked for and whether it was typed or came
  from the part's size (T1);
* the largest facet error -- the chordal deviation OCCT measured, per
  surface where the face is known (T2);
* the finest snappy cell on each surface, base / 2^maxLevel (T2);
* whether the facets are coarser than that cell allows, and the deflection
  a re-tessellation should ask for to match (T3);
* the body's own deflection, where it carries one (T4, ``override``).

"Coarser" means a facet error above :data:`FACET_ERROR_FRACTION` of the
finest cell on that surface: snappy snaps the cell faces onto the facets, so
a facet that sits further off the CAD than a tenth of the cell puts that
error into the mesh at the level that was meant to resolve the shape.
"""
from __future__ import annotations

import math

#: The largest facet error a surface's finest snappy cell tolerates, as a
#: fraction of that cell.
FACET_ERROR_FRACTION = 0.1

#: Where a surface's facet error comes from.
ERROR_MEASURED = 'occt_measured'
ERROR_FROM_DEFLECTION = 'requested_deflection'
ERROR_UNKNOWN = 'unknown'


def finest_cell(base_cell, level) -> float | None:
    """``base / 2^level``, or ``None`` without a base cell."""
    try:
        base = float(base_cell)
    except (TypeError, ValueError):
        return None
    if not base > 0 or not math.isfinite(base):
        return None
    return base / float(2 ** max(0, int(level or 0)))


def target_facet_error(finest) -> float | None:
    """The largest facet error *finest* tolerates."""
    return None if finest is None else float(finest) * FACET_ERROR_FRACTION


#: The share of the scaled request actually asked for. The ratio of error
#: reached to deflection asked is not constant: MEASURED on `elbow.step`,
#: asking 1 mm then the scaled request still overshot the target by 8 %.
MATCH_MARGIN = 0.8


def matching_deflection(target, requested=None, measured=None) -> float | None:
    """The linear deflection to ask OCCT for so the error meets *target*.

    The error OCCT reaches is not the deflection asked: MEASURED on
    `helical_pipe.step`, 0.44 mm at 0.1 mm asked. Where both are known the
    request is scaled by that ratio, and by :data:`MATCH_MARGIN` because
    the ratio drifts with the deflection, so one press matches; never
    coarser than *target* itself.
    """
    if target is None:
        return None
    ratio = 1.0
    try:
        if requested and measured and float(requested) > 0:
            ratio = max(1.0, float(measured) / float(requested))
    except (TypeError, ValueError):
        ratio = 1.0
    return MATCH_MARGIN * float(target) / ratio


def _current_facet_error(entry) -> dict:
    """The entry's facet-error record, if it describes the live revision."""
    record = entry.get('facet_error') or {}
    try:
        if int(record.get('revision', -1)) != int(entry.get('revision', 1)):
            return {}
    except (TypeError, ValueError):
        return {}
    return record


def _requested(entry):
    values = entry.get('tessellation') or {}
    if values.get('relative'):
        return None
    try:
        value = float(values.get('linear_deflection'))
    except (TypeError, ValueError):
        return None
    # DP-520: an entry without the unit marker holds the reader's unit.
    if entry.get('tessellation_unit') != 'm':
        from foammesh.core.geometry.store import stored_tessellation
        try:
            value = float(stored_tessellation(entry)['linear_deflection'])
        except (KeyError, TypeError, ValueError):
            return None
    return value if value > 0 else None


def _override(entry) -> dict | None:
    """Plan 54 T4. The body's own deflection, if it carries one."""
    from foammesh.core.geometry.store import tessellation_override

    return tessellation_override(entry)


def entry_readout(entry: dict, *, base_cell=None, levels=None,
                  applies: bool = True) -> dict:
    """The readout of one CAD entry (see the module docstring)."""
    levels = levels or {}
    by_patch_level = levels.get('by_patch') or {}
    by_geometry_level = levels.get('by_geometry') or {}
    geometry_id = str(entry.get('geometry_id') or '')
    tessellation = dict(entry.get('tessellation') or {})
    requested = _requested(entry)
    record = _current_facet_error(entry)
    measured_max = record.get('max_m')
    by_patch_error = record.get('by_patch') or {}
    triangles_by_patch = record.get('triangles_by_patch') or {}
    surfaces = []
    for patch in entry.get('patches') or ():
        if patch.get('no_faces'):
            continue
        uuid = str(patch.get('patch_uuid') or '')
        # DP-6854. A patch merged by hand has its members' numbers.
        members = [str(item.get('patch_uuid') or '')
                   for item in patch.get('members') or [patch]]
        errors = [by_patch_error.get(item) for item in members]
        counts = [triangles_by_patch[item] for item in members
                  if item in triangles_by_patch]
        error, source = (None if None in errors else max(errors),
                         ERROR_MEASURED)
        if error is None and measured_max is not None:
            error = measured_max
        if error is None and requested is not None:
            error, source = requested, ERROR_FROM_DEFLECTION
        if error is None:
            source = ERROR_UNKNOWN
        level = by_patch_level.get(uuid)
        if level is None:
            level = by_geometry_level.get(geometry_id)
        finest = finest_cell(base_cell, level) if level is not None else None
        target = target_facet_error(finest)
        coarse = bool(applies and error is not None and target is not None
                      and float(error) > target * (1 + 1e-9))
        surfaces.append({
            'patch_uuid': uuid, 'name': str(patch.get('name') or ''),
            'triangles': sum(counts) if counts else None,
            'largest_facet_error_m': (None if error is None
                                      else float(error)),
            'facet_error_source': source,
            'max_level': None if level is None else int(level),
            'finest_cell_m': finest,
            'target_facet_error_m': target,
            'coarse': coarse,
        })
    coarse_rows = [row for row in surfaces if row['coarse']]
    finest_all = [row['finest_cell_m'] for row in surfaces
                  if row['finest_cell_m'] is not None]
    if measured_max is not None:
        largest, largest_source = float(measured_max), ERROR_MEASURED
    elif requested is not None:
        largest, largest_source = requested, ERROR_FROM_DEFLECTION
    else:
        largest, largest_source = None, ERROR_UNKNOWN
    target = min((row['target_facet_error_m'] for row in coarse_rows),
                 default=None)
    matching = matching_deflection(target, requested, measured_max)
    readout = {
        'geometry_id': geometry_id,
        'name': str(entry.get('name') or geometry_id),
        'revision': int(entry.get('revision', 1) or 1),
        'triangles': int(entry.get('cells') or 0),
        'linear_deflection_m': requested,
        'angular_deflection_deg': tessellation.get('angular_deflection_deg'),
        'relative': bool(tessellation.get('relative', False)),
        # Plan 54 T4: 'override' when the body carries its own deflection.
        'deflection_source': str(entry.get('tessellation_source') or 'typed'),
        'override': _override(entry),
        'largest_facet_error_m': largest,
        'facet_error_source': largest_source,
        'finest_cell_m': min(finest_all) if finest_all else None,
        'surfaces': surfaces,
        'coarse': bool(coarse_rows),
        'coarse_surfaces': [row['name'] for row in coarse_rows],
        'matching_deflection_m': matching,
        'warning': None,
    }
    if coarse_rows:
        readout['warning'] = warning_text(readout, coarse_rows)
    return readout


def _length(metres) -> str:
    from foammesh.core.geometry.units import _length_text

    return _length_text(float(metres))


def warning_text(readout: dict, coarse_rows: list) -> str:
    """One sentence a person reads beside the Re-tessellate press."""
    worst = max(coarse_rows, key=lambda row: (
        row['largest_facet_error_m'] / row['target_facet_error_m']))
    others = len(coarse_rows) - 1
    where = (f"{worst['name'] or 'a surface'}"
             + (f' and {others} more surface' + ('s' if others > 1 else '')
                if others else ''))
    text = (f"{readout['name']}: the facets are up to "
            f"{_length(worst['largest_facet_error_m'])} off the CAD on "
            f"{where}, coarser than the finest snappyHexMesh cell there "
            f"({_length(worst['finest_cell_m'])}, level "
            f"{worst['max_level']}) allows.")
    if readout.get('matching_deflection_m'):
        text += (f" Re-tessellate at "
                 f"{_length(readout['matching_deflection_m'])} to match.")
    return text


def readout(entries, *, applies: bool, reason: str = '', base_cell=None,
            base_cell_reason: str = '', levels=None) -> dict:
    """The tessellation readout of every CAD entry in *entries*."""
    geometries = [entry_readout(entry, base_cell=base_cell, levels=levels,
                                applies=applies)
                  for entry in entries]
    return {
        'applies': bool(applies),
        'reason': str(reason or ''),
        'base_cell_m': base_cell,
        'base_cell_reason': str(base_cell_reason or ''),
        'facet_error_fraction': FACET_ERROR_FRACTION,
        'geometries': geometries,
        'warnings': [item['warning'] for item in geometries
                     if item['warning']],
    }
