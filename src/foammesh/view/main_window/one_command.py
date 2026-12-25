"""DP-8696. One press that starts several programs is one command.

"Refine & Proceed" runs Castellation and then Snap, each a run of its own. The
mesh an unlock put aside went with the first that ended well, so a Cancel in
the second left the case with a mesh nobody asked for and nothing to go back
to. Here it stays until the whole press has ended well.
"""
from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace

from foammesh.core.jobs import unlock_transaction


def _case_of(branch) -> str:
    folder = getattr(branch, '_caseFolder', None)
    case = folder() if callable(folder) else None
    return str(case) if case and isinstance(case, (str, os.PathLike)) else ''


@asynccontextmanager
async def one_command(branch):
    """Hold the undo copy of the branch's case. The body sets ``finished`` on
    what it is given once all it was asked for has ended well."""
    command = SimpleNamespace(finished=False)
    case = _case_of(branch)     # another case can be open at the end
    if case:
        unlock_transaction.hold_undo(case)
    try:
        yield command
    finally:
        if case and command.finished:
            # It deletes the copy of a mesh.
            await asyncio.to_thread(unlock_transaction.release_undo, case,
                                    accepted=True)
        elif case:
            unlock_transaction.release_undo(case, accepted=False)
