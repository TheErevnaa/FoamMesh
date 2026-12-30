"""Deterministic, advice-only mapping from checkMesh failures to remedies.

An action is one of ``core.mesh.repair.RepairOperation``: what Mesh repair has.
"""
from __future__ import annotations

from .checkmesh_parser import substantive_warnings

_COLLAPSE = 'collapse_edges'


def recommendations(result) -> list[dict]:
    details = [line for line in (result.failed_check_details
                                 or result.warnings or ())
               if substantive_warnings([str(line).strip()])]
    output = []
    for detail in details:
        text = detail.lower()
        if 'negative' in text or 'zero volume' in text:
            actions = [_COLLAPSE]
            advice = ('Mesh again with smaller cells where the failed cells are, or with '
                      'fewer or thinner layers there. Where they come from very short '
                      'edges, collapsing these can be enough.')
        elif 'skew' in text:
            actions = []
            advice = ('Increase local surface refinement or adjust snapping; no post-mesh '
                      'utility reliably fixes clustered high skewness.')
        elif 'non-orth' in text:
            actions = []
            advice = ('Mesh again with smaller cells where the failed faces are, or with '
                      'smaller steps between large and small cells.')
        elif 'open' in text or 'illegal face' in text or 'topolog' in text:
            actions = []
            advice = ('Look at the failed faces in the 3D view, then close gaps and overlaps '
                      'of the geometry there and mesh again.')
        elif 'short edge' in text:
            actions = [_COLLAPSE]
            advice = 'Collapse the short edges that were found.'
        else:
            actions = []
            advice = 'No automated remedy is known; inspect the reported set and source controls.'
        output.append({'failure': detail, 'actions': actions, 'advice': advice,
                       'automated_remedy': bool(actions)})
    if not output:
        output.append({
            'failure': 'No parsed failure details', 'actions': [],
            'advice': ('Run mesh check with failed-set output enabled; no automated remedy '
                       'can be selected without a classified failure.'),
            'automated_remedy': False,
        })
    return output
