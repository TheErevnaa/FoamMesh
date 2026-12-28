#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""DP-9457. A model that brings its own fluid volume needs no outer domain.

The outer domain (``gmsh/farfield``) cuts every imported volume out of the
box around it, so the run refuses it beside a volume typed fluid. The
external aerodynamics preset switches it on before there is a model, and the
model of a wind tunnel then brought its own: the refusal came at the run.
"""
from __future__ import annotations

ENABLED_FIELD = 'gmsh.describe_geometry.enabled'
ENABLED_PATH = 'gmsh/farfield/enabled'


def own_fluid(configuration) -> list[str]:
    """The names of the fluid volumes the mesh is to have, of the model."""
    rows = ((configuration or {}).get('gmsh') or {}).get('volumeControls')
    names = []
    for key, row in (rows or {}).items():
        if not isinstance(row, dict):
            continue
        kind = row.get('volumeType')
        if (str(getattr(kind, 'value', kind) or '') == 'fluid'
                and row.get('enabled') in (None, True, 'true', 'True')
                and row.get('included') in (None, True, 'true', 'True')):
            names.append(str(row.get('name') or key))
    return names


def _brings(names) -> str:
    return 'The model brings its own fluid volume{0} {1}'.format(
        's' if len(names) > 1 else '', ', '.join(names))


def switched_off(names) -> str:
    return (f'{_brings(names)}, so the outer domain the preset had switched '
            'on is off. The other settings of the preset are kept.')


def not_switched_on(names) -> str:
    return (f'{_brings(names)}, so the preset leaves the outer domain off.')


def not_needed(names) -> str:
    return f'{_brings(names)}: no outer domain is needed.'


def conflict(names) -> str:
    """Said while the outer domain is on, before a run refuses it."""
    return (f'{_brings(names)}, and the outer domain is on: it would cut '
            'the model out of its box, and the mesh run is refused. Switch '
            'the outer domain off.')


__all__ = ['ENABLED_FIELD', 'ENABLED_PATH', 'conflict', 'not_needed', 'not_switched_on',
           'own_fluid', 'switched_off']
