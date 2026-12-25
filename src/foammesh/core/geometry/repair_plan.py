"""Pure, deterministic readiness-to-repair plan builder."""
from __future__ import annotations

import hashlib
import json
from uuid import uuid4


ACTION_ORDER = (
    'tess.weld', 'tess.dedupe', 'tess.orient', 'tess.drop_fragments',
    # DP-8887. The fins first: the rim of one is no hole to fill.
    'tess.fix_nonmanifold', 'tess.fill_holes', 'tess.collapse_slivers',
    'tess.detect_intersections')


def working_tolerance(census: dict | None, bounds) -> float:
    """The tolerance a CAD repair works at when nobody typed one, in metres.

    DP-530. Both terms are in metres: the bounding box is the metre surface's,
    and the census is converted out of the shape's units where it is taken.
    """
    bounds = bounds or ()
    diagonal = (sum((bounds[i * 2 + 1] - bounds[i * 2]) ** 2
                    for i in range(3)) ** .5 if len(bounds) == 6 else 1.0)
    return max(float((census or {}).get('avg', 0) or 0), diagonal * 1e-6)


def suggest(readiness_report: dict, route: str = 'tessellated') -> dict:
    requested = set()
    max_hole_size = None
    geometry_id = None
    revision = None
    for geometry in readiness_report.get('geometries', ()):
        geometry_id = geometry_id or geometry.get('geometry_id')
        revision = revision or geometry.get('revision')
        for finding in geometry.get('diagnostics', {}).get('findings', ()):
            if finding.get('count', 0) <= 0:
                continue
            requested.update(finding.get('repairable_by', ()))
            if finding.get('kind') == 'open_edges':
                max_hole_size = finding.get('characteristic_size')
    actions = []
    if route == 'cad':
        from .cad.healing_pipeline import CAD_ACTION_ORDER
        selected_geometry = next(iter(readiness_report.get('geometries', ())), {})
        bounds = selected_geometry.get('bbox') or ()
        diagonal = (sum((bounds[i * 2 + 1] - bounds[i * 2]) ** 2
                        for i in range(3)) ** .5 if len(bounds) == 6 else 1.0)
        diagnostics = selected_geometry.get('diagnostics', {}).get('findings', ())
        cad_finding = next((item for item in diagnostics
                            if item.get('kind') == 'cad_validity'), {})
        census = cad_finding.get('details', {}).get('census', {}).get(
            'tolerance_census', {})
        # DP-530. The census used to be in the shape's units -- millimetres
        # for STEP -- against a floor in metres, and the larger of the two
        # was then handed to OCCT as millimetres. The tolerance the plan
        # carries is in metres; the healing backend converts it.
        working = working_tolerance(census, bounds)
        size_finding = next((item for item in diagnostics
                             if item.get('kind') == 'small_features_vs_target'), {})
        target_size = size_finding.get('details', {}).get('target_cell_size')
        # DP-532. With no target cell size to grade against, the repaired
        # solid is re-faceted as finely as it was imported (F-10). The plan
        # used to say `0.1` here, which the re-tessellation applies in
        # metres: every repair without a target re-faceted the part at a
        # 0.1 m chord, a thousand times coarser than the 0.1 mm it was
        # imported at, and silently.
        from .store import stored_tessellation, tessellation_params
        imported = tessellation_params(stored_tessellation(selected_geometry))
        linear = (float(imported.linear_deflection)
                  if not target_size else max(diagonal * 1e-5,
                  min(diagonal * 1e-2, float(target_size) / 5)))
        angular = float(imported.angular_deflection_deg)
        actions = [
            {'action': action, 'params': (
                {'tolerance': working} if action in {
                    'cad.fix_shape', 'cad.sew', 'cad.fix_wireframe',
                    # DP-8060. With no tolerance it took faces under a
                    # millionth of a millimetre, which is none.
                    'cad.remove_small_faces'} else
                {'linear_deflection': linear, 'angular_deflection_deg': angular}
                if action == 'cad.retessellate' else {}),
             'enabled': action not in {'cad.remove_small_faces', 'cad.unify_same_domain'}}
            for action in CAD_ACTION_ORDER]
    else:
        from .diagnostics.repair import TESSELLATED_ACTIONS

        for action in ACTION_ORDER:
            if action not in requested:
                continue
            # Plan 26 WP7.2/WP7.4. A band-0 action reports and changes nothing,
            # so it is not part of a *plan*: including it would make a
            # `wrap_recommended` geometry look as though a one-click repair
            # would help. It reaches the user through its finding's repair
            # actions instead, which is what naming it in `repairable_by`
            # bought -- discovery, not a false promise of a fix.
            if TESSELLATED_ACTIONS[action].band == 0:
                continue
            params = {}
            if action == 'tess.fill_holes' and max_hole_size:
                params['max_hole_size'] = float(max_hole_size)
            actions.append({'action': action, 'params': params, 'enabled': True})
    canonical = {'geometry_id': geometry_id, 'base_revision': revision,
                 'route': route, 'actions': actions}
    digest = hashlib.sha256(json.dumps(
        canonical, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return {
        'plan_id': f'rp-{uuid4().hex}', **canonical,
        'digest': f'sha256:{digest}',
    }
