"""The levels of the volumes at the walls of a large geometry (DP-8223).

A layer thickness that is a share of the cell at the wall is turned into a
length with that cell, and a volume refinement changes it (DP-8229). MEASURED
with a sphere of a million triangles: finding its level held the window for
13 s. It is found in a thread before the command that reads it, and kept
until the geometry, the refinements or the region points change.
"""
from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)

GROUPS = ('meshing.layers.groups.create', 'meshing.layers.groups.patch')
#: Those that write the dictionaries, or show them.
WRITES = ('workflow.effective_dictionaries',
          'workflow.generate_dictionaries', 'workflow.run_pipeline',
          'workflow.run_stage')


def _asked(domain, session, data, skins) -> list:
    """Of each base grid the command reads: that of the case, and that of
    the unit box a written case is read again with."""
    from foammesh.core.geometry import BBox
    from foammesh.openfoam.case_builder import CaseBuilder

    bounds, found = domain._generation_bounds(session), []
    for box in (bounds, (0, 1, 0, 1, 0, 1)):
        asked = None if box is None else CaseBuilder(
            data, BBox(*box)).volume_levels_asked(skins)
        if asked is not None and asked.is_large() and not asked.is_known():
            found.append(asked)
    return found


def _reads(session, command) -> bool:
    if command.operation in GROUPS:
        fields = command.parameters.get('fields') or {}
        return (command.operation == GROUPS[0]
                or not {'relative_sizes', 'thickness_model'}.isdisjoint(
                    fields))
    if command.operation not in WRITES:
        return False
    from foammesh.openfoam.case_builder import CaseBuilder

    return CaseBuilder(session.state.db, None).reads_wall_cells()


async def ready(domain, session, command) -> None:
    """Find what *command* reads of a large geometry with the window free."""
    if command.operation not in GROUPS + WRITES:
        return
    try:
        if not _reads(session, command):
            return
        skins: dict = {}
        asked = _asked(domain, session, session.state.checkout(), skins)
    except Exception:  # noqa: BLE001 - the command itself says what is wrong
        logger.debug('the wall levels were not asked for', exc_info=True)
        return
    for question in asked:
        await asyncio.to_thread(question.answer)
