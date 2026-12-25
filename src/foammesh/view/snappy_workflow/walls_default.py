"""The default *walls* refinement group and the project feature angle's writes.

Plan 40 UXA2 (#3, #31, F1c, 4.1.2).

A new snappy case used to leave its walls at level 0 and explain why in a
paragraph; the first mesh was poor (F1b). It now holds one surface refinement
group, *walls*. Which surfaces it binds, at which levels, and when it is made
is decided in ``core/meshing/walls_default`` (DP-6063), which the run path
asks too; this module is the pages' write of that decision.

The project feature angle (``mesh/featureAngle``) is written here as well:
:func:`apply_project_angle` is the one write that changes every place the
angle is read (see ``core/facade/feature_angle.py``).
"""
from __future__ import annotations

from dataclasses import replace

from foammesh.core.facade import feature_angle as angles
from foammesh.core.meshing import walls_default as model
from foammesh.view.facade_client import (
    in_open_step, keeps_still, query, submit)

GROUP_NAME = model.GROUP_NAME
DEFAULTED_FIELD = 'meshing.castellation.defaulted'
REFINEMENT_COLLECTION = 'meshing.castellation.surface_refinements'

#: Stands for the group that is about to be made.
NEW_GROUP = 'new'

_building: set = set()


def _configuration(client) -> dict:
    try:
        return client.configuration() or {}
    except Exception:                                    # noqa: BLE001
        return {}


def case_was_defaulted(client) -> bool:
    return model.was_defaulted(_configuration(client))


def prepared_manifest(client):
    """The prepared geometry's group manifest, or ``None``."""
    try:
        payload = query(client, 'geometry.prepared.current', {}).payload or {}
    except Exception:                                    # noqa: BLE001
        return None
    prepared = payload.get('prepared')
    if not isinstance(prepared, dict):
        return None
    manifest = prepared.get('group_manifest')
    if not isinstance(manifest, dict) or not manifest:
        manifest = prepared if 'groups' in prepared else None
    return manifest


def derived_levels(client) -> tuple:
    """``(min, max, feature)`` level for the case's Mesh size choice."""
    return model.derived_levels(_configuration(client))


def ensure_walls_group(client, then=None) -> bool:
    """Make the case's *walls* group once; ``True`` when a write was sent.

    The decision is ``core/meshing/walls_default.plan_walls_group``, the one
    the run path asks (DP-6063): nothing without a surface to bind, nothing
    after the case has had its say, and only the mark over a group already
    present, and nothing while the case stands where an Undo or
    a Restore put it. The group, its bindings and the mark are one command
    and one step of the history (DP-8265), written as the run path writes them.
    """
    key = id(client)
    if key in _building or keeps_still(client):            # DP-8254
        return False
    configuration = _configuration(client)
    if model.was_defaulted(configuration):
        return False
    plan = model.plan_walls_group(configuration, prepared_manifest(client))
    if plan is None:
        return False
    if plan.mark_only:
        # DP-8429. While the group is being written, the mark is part of it.
        with in_open_step(client):
            submit(client, 'configuration.patch',
                   {'patch': {DEFAULTED_FIELD: True}})
        return False
    from .refinement_membership import RefinementMembership, SURFACE

    # The rows the picker binds for the plan: a merged boundary is bound
    # whole.
    picker = RefinementMembership(client, SURFACE)
    picker.load(None)
    picker.setChecked(list(plan.rows))
    data = client.checkout()
    model.apply_walls_group(data, replace(
        plan, rows=tuple(sorted(picker.pending(NEW_GROUP), key=model._order))))
    _building.add(key)

    def finish(*_args) -> None:
        _building.discard(key)
        if then is not None:
            then()

    submit(client, 'configuration.commit_working_copy', {
        'working_copy': data, 'action': 'default walls group',
        'target': model.REFINEMENTS,
        'reason': 'proposed: no surface refinement group was set'},
        then=finish)
    return True


def refinement_groups(client) -> dict:
    groups = (_configuration(client).get('castellation') or {}).get(
        'refinementSurfaces') or {}
    return {str(key): dict(value) for key, value in groups.items()
            if isinstance(value, dict)}


def apply_project_angle(client, included: float, then=None) -> None:
    """Set the project feature angle from an included angle and fan it out.

    One configuration write for the project angle and the places stored in
    the configuration, which writes the angle of every refinement group with
    it (DP-7141); then one write per group that still holds another, so that
    the change is one step of the history (DP-7864). The project angle is
    left alone when it is unchanged, so re-entering the included angle to fix
    a disagreement between groups does not overwrite a resolve angle the user
    typed.
    """
    configuration = _configuration(client)
    target = angles.project_angle_from_included(included)
    current = angles.project_angle(configuration)
    value = angles.included_angle(target)

    def write_groups(pending=None, index: int = 0) -> None:
        if pending is None:
            pending = [
                entity_id
                for entity_id, group in refinement_groups(client).items()
                if _angle_of(group) is None
                or abs(_angle_of(group) - value) >= 1e-9]
        if index >= len(pending):
            if then is not None:
                then(True)
            return

        def written(result) -> None:
            if getattr(result, 'status', 'accepted') != 'accepted':
                if then is not None:
                    then(result)
                return
            write_groups(pending, index + 1)

        submit(client, REFINEMENT_COLLECTION + '.patch',
               {'entity_id': pending[index],
                'fields': {angles.INCLUDED_ANGLE_KEY: value}}, then=written)

    if abs(target - current) < 1e-9 and (
            (_configuration(client).get('mesh') or {}).get('featureAngle')
            is not None):
        write_groups()
        return
    patch = angles.project_patch(configuration, target)

    def project_written(result) -> None:
        if getattr(result, 'status', 'accepted') != 'accepted':
            if then is not None:
                then(result)
            return
        write_groups()

    submit(client, 'configuration.patch', {'patch': patch},
           then=project_written)


def _angle_of(group: dict):
    try:
        return float(group.get('includedAngle'))
    except (TypeError, ValueError):
        return None
