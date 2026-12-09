"""Plan 54 W5 (rule 1, Q11): the one question each step asks.

Plan 54 section 4.4, rule 1: "Every step answers one question, written under
its title." The settings sheet's header draws the question on the line under
``N. Title`` (``sheetStepQuestion``), and the window's local-API read of the
header (``window.sheet``) answers it as ``question``.

A row is named by the id the outline and the completion lock already use:
``setup.geometry`` and ``setup.preparation`` for the two shared steps, the
task id of the row's own task for the mesher's rows. Ids are code words and
never change (decision 10); only the words here are the window's.

The words are the plan's table (section 4.4, "The steps"), in sentence case.
Where the two meshers ask the same step differently (Preparation), the
mesher's own entry wins over the shared one.
"""
from __future__ import annotations

from foammesh.db.configurations_schema import Step

#: The shared steps, by the outline's numbered step.
SETUP_ROW_IDS = {
    Step.GEOMETRY: 'setup.geometry',
    Step.GEOMETRY_REPAIR: 'setup.preparation',
}

#: ``row id -> question`` on every mesher.
SHARED: dict[str, str] = {
    'setup.geometry': 'What is each surface and solid?',
    'setup.preparation': 'Is the geometry fit to mesh?',
    'common.export': 'Where does it go, in which form?',
}

#: ``mesher -> row id -> question``; a mesher's entry wins over ``SHARED``.
BY_MESHER: dict[str, dict[str, str]] = {
    'snappy': {
        'snappy.domain_regions': 'Where is the fluid, where the solids?',
        'snappy.base_grid': 'How coarse is the background grid?',
        'snappy.surface_features':
            'How fine at each surface and in each volume?',
        'snappy.layers': 'Which walls get layers, how thick?',
        'snappy.qa': 'Is the mesh good enough?',
    },
    'gmsh': {
        'setup.preparation': 'Is the CAD fit to mesh?',
        'gmsh.global_sizing': 'How fine, and where?',
        'gmsh.volume_controls': 'Which volumes are structured or swept?',
        'gmsh.boundary_layers': 'Which walls get layers, how thick?',
        'gmsh.periodic': 'Which faces repeat?',
        'gmsh.compute': 'Make the mesh.',
        'gmsh.qa': 'Is the mesh good enough?',
    },
}


def mesher_of(row_id: str, engine_id: str = '') -> str:
    """The mesher a row belongs to: its task's prefix, else ``engine_id``."""
    prefix = str(row_id or '').split('.', 1)[0]
    if prefix in BY_MESHER:
        return prefix
    return str(engine_id or '')


def question(row_id: str, engine_id: str = '') -> str:
    """The question the row ``row_id`` asks, '' for a row that asks none."""
    row_id = str(row_id or '')
    own = BY_MESHER.get(mesher_of(row_id, engine_id)) or {}
    return own.get(row_id) or SHARED.get(row_id, '')


def all_rows() -> dict[tuple[str, str], str]:
    """Every ``(mesher, row id) -> question`` pair, for the tests."""
    rows = {}
    for mesher, own in BY_MESHER.items():
        for row_id in tuple(SHARED) + tuple(own):
            rows[(mesher, row_id)] = question(row_id, mesher)
    return rows
