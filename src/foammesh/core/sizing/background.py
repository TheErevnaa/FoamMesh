"""The automatic size field as the Gmsh run's background field (Plan 41 GN25f).

``sizeField/useAsBackground`` is the Gmsh route's "Automatic" tier (Plan 41
4.8.4 first row). While it is on, the run builds the saved field as a
``PostView`` background (``sizefield_consumer_v1``), combines it with the user's
own fields as the user chose, and holds ``Mesh.MeshSizeExtendFromBoundary``,
``Mesh.MeshSizeFromPoints`` and ``Mesh.MeshSizeFromCurvature`` at 0 (they would
outvote it). Both ways a Gmsh mesh is made use this one block: the batch job
(``write_job`` -> ``runner_v1``) and the resident session
(``GenerateController``).

A field that is switched on but cannot be used is a refusal that says why, never
a mesh made without it: that was the fault (the run ignored the field).
"""
from __future__ import annotations

from . import field_runner

FIELD_PATH = 'sizeField/useAsBackground'
#: Fields with more leaves than this are read through Gmsh's Octree field.
OCTREE_LEAVES = 20000
CLIENT_FIELD = 'sizing.field.use_as_background'
ARRAYS = ('nodes_xyz', 'nodes_size', 'hexes')


class AutomaticFieldRefusal(ValueError):
    """The automatic field is on and cannot be used; the text says why."""


def _get(db, path, default=None):
    try:
        value = db.getValue(path)
    except Exception:                                       # noqa: BLE001
        return default
    return default if value is None else getattr(value, 'value', value)


def is_on(db) -> bool:
    """Whether the run uses the field. The Background box of the settings row
    is stored with this (``field_catalogue.in_step_with_row``, DP-8275)."""
    return bool(_get(db, FIELD_PATH, False))


#: DP-8792. Said once, when a typed target size takes the field off.
TYPED_INSTEAD = ('The mesh follows the typed target size now, not the size '
                 'field. Apply proposals brings the size field back.')
#: DP-8792. Why the store holds the switch as one that waits for an Apply.
SET_ASIDE = 'A target size was typed.'
#: DP-8792. Said by Apply when the field decides beside a typed target size.
TARGET_KEPT = ('The mesh follows the size field. The typed target size is '
               'kept and only limits the largest cells.')


def typed_instead(db, case_path, patch) -> bool:
    """DP-8792. Whether *patch* types a target size over the field in use.

    MEASURED live: 7 mm typed beside a field of 4.5 mm gave the same mesh,
    cell for cell, and nothing said so. The person's number is the later
    choice, so the field is no longer the background. Not for a number that
    is there already, nor for the one the field proposes itself, and not
    when the patch says what the field is to be.
    """
    from .gmsh_mapping import GLOBAL_TARGET
    if not isinstance(patch, dict) or GLOBAL_TARGET not in patch \
            or CLIENT_FIELD in patch or not is_on(db):
        return False
    try:
        size = float(patch[GLOBAL_TARGET])
    except (TypeError, ValueError):
        return False                    # emptied: no size is asked for
    from .proposals import _same
    from .service import current_values, store_for
    held = current_values(db, [GLOBAL_TARGET])[0].get(GLOBAL_TARGET)
    entry = store_for(case_path).entries.get(GLOBAL_TARGET)
    return size > 0 and not _same(size, held) and not (
        entry is not None and _same(size, entry.value))


def set_aside(db, case_path) -> dict:
    """DP-8792. What is stored with a typed target size to take the field off
    the mesh: the switch, and the points per circle Apply put at 0 because
    the field sizes the round parts. Without either they had no refinement."""
    from .gmsh_mapping import FROM_CURVATURE
    from .service import current_values, store_for
    entry = store_for(case_path).entries.get(FROM_CURVATURE)
    held = current_values(db, [FROM_CURVATURE])[0].get(FROM_CURVATURE)
    ours = entry is not None and entry.source == 'field' \
        and entry.applied == 0 and held is not None and not int(float(held))
    return {CLIENT_FIELD: False, **({FROM_CURVATURE: None} if ours else {})}


def block(case_path, on: bool, state: str, translate=None,
          geometry: str = '', flat: bool = False) -> dict:
    """``{}`` while the tier is off, else the block the run is given.

    ``state`` is the field's state (``service.field_status`` or the status
    query) and ``geometry`` its reason why no geometry is prepared;
    ``translate`` turns the field folder into the runtime's own path (the
    profile's ``translate_host_path``). A switched-on tier that cannot be
    used raises ``AutomaticFieldRefusal``. DP-8939: a ``flat`` section has no
    field to be computed, so it is meshed with the sizes of the page.
    """
    if not on or flat:
        return {}
    folder = field_runner.field_dir(case_path)
    record = field_runner.saved_run(case_path)
    missing = [name for name in ARRAYS if not (folder / f'{name}.npy').is_file()]
    if state == 'none' or record is None or missing:
        raise AutomaticFieldRefusal(
            'the automatic size field is switched on and no field has been '
            'computed for this project: '
            + ('prepare the geometry, then ' if geometry else '')
            + 'compute it on the Sizing step, or '
            'switch "Use the field as the background size" off.')
    if geometry:
        # DP-7335. Computing would be refused for the same reason.
        raise AutomaticFieldRefusal(
            'the automatic size field is switched on and cannot be used: '
            + geometry + '. Prepare the geometry, then compute the field on '
            'the Sizing step, or switch "Use the field as the background '
            'size" off.')
    if state == 'stale':
        raise AutomaticFieldRefusal(
            'the automatic size field was computed for other geometry or '
            'other inputs: compute it again on the Sizing step, or switch '
            '"Use the field as the background size" off.')
    directory = translate(folder) if translate is not None else str(folder)
    leaves = record.get('leaves') or 0
    # GN25f: a PostView lookup in a large field does not finish (measured:
    # 202,819 leaves ran past 150 s without a tetrahedron); Gmsh's Octree
    # wrapper reads it in 13 s. Small fields stay exact.
    return {'directory': directory, 'octree': leaves > OCTREE_LEAVES,
            'key': record.get('key'), 'leaves': record.get('leaves'),
            'toolVersion': record.get('tool_version')}
