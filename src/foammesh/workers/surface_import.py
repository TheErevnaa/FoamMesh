"""The import of a large STL or CAD file, in the worker process (DP-7973).

The window's side is :mod:`foammesh.core.geometry.large_import`.
"""
from __future__ import annotations

import json
from pathlib import Path


def run(args: dict) -> dict:
    """The import itself, in the worker process."""
    import numpy as np

    from foammesh.core.geometry import GeometryArtifactStore
    from foammesh.core.geometry.diagnostics import budget as budget_module
    from foammesh.view.geometry.entry_pieces import _composeEntry, packed
    from foammesh.view.geometry.stl_utility import StlImporter

    asked = args['parameters']
    out = Path(asked['out'])

    def progress(check, fraction, message):
        with open(out / 'progress.jsonl', 'a', encoding='utf-8') as file:
            file.write(json.dumps([check, fraction, str(message)]) + '\n')

    budget = budget_module.budget_from_settings(
        'geometry.import', on_progress=progress)
    budget.policy = budget_module.BudgetPolicy(asked['policy'])
    budget.maximum_seconds = asked['maximum_seconds']
    entry = GeometryArtifactStore(asked['case']).import_file(
        asked['source'], budget=budget, unit=asked['unit'],
        tessellation=asked['tessellation'])
    record, arrays = packed(*_composeEntry(
        StlImporter(), entry, Path(asked['source']).stem))
    table = []
    with open(out / 'arrays.bin', 'wb') as file:
        for array in arrays:
            array = np.ascontiguousarray(array)
            file.write(bytes(-file.tell() % 64))
            table.append([file.tell(), array.nbytes, array.dtype.str,
                          list(array.shape)])
            file.write(array.tobytes())
    (out / 'surfaces.json').write_text(json.dumps(
        {'surfaces': record, 'arrays': table}), 'utf-8')
    return {'entry': entry, 'warnings': list(budget.warnings)}


def assess(args: dict) -> dict:
    """The diagnostics of one stored surface."""
    from foammesh.core.geometry import GeometryArtifactStore

    asked = args['parameters']
    store = GeometryArtifactStore(asked['case'])
    item, = [item for item in store.entries()
             if item['geometry_id'] == asked['geometry_id']]
    return {'diagnostics': store.diagnostics_of(
        item, asked['target_cell_size'], asked['engine'])}


def compare(args: dict) -> dict:
    """DP-8384. The bodies of ``{id: file}`` that occupy the same space."""
    from foammesh.core.geometry.large_import import overlapping_here

    read, pairs, unchecked = overlapping_here(args['parameters']['artifacts'])
    return {'read': read, 'pairs': pairs, 'unchecked': unchecked}
