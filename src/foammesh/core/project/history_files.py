#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""The transaction history and the proposals, kept beside the configuration.

They are what lets a case that is opened again say what was done to it. They
are not critical: a file that is missing, damaged or of another shape means
"no prior history" and never blocks the case (DP-7239).
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from foammesh.support import own_writes
from foammesh.support.utils import replace_retrying

logger = logging.getLogger(__name__)

HISTORY_FILE = 'foammesh_history.json'
PROPOSALS_FILE = 'foammesh_proposals.json'


def write_json(path: Path, value) -> None:
    """Write a FoamMesh-owned JSON document without truncating its prior value."""
    temporary = path.with_suffix(f'{path.suffix}.tmp')
    try:
        with temporary.open('w', encoding='utf-8', newline='\n') as output:
            # dumps, not dump: only that one uses the fast encoder.
            output.write(json.dumps(value))
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
        replace_retrying(temporary, path)
        own_writes.record(path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _signature(storage: Path, state):
    last = state.log.last()
    return (str(storage), len(state.log), last.tx_id if last else None,
            tuple((p.proposal_id, p.status, len(p.items)) for p in state.proposals()))


def save_history(storage: str | Path, state) -> None:
    """Write *state*'s history into the folder *storage* if it has grown."""
    storage = Path(storage)
    with state.changing():          # of one moment; written outside it
        signature = _signature(storage, state)
        if getattr(state, '_history_on_disk', None) == signature:
            return
        history, proposals = state.dump_history(), state.dump_proposals()
    if not history and not proposals:
        return
    try:
        write_json(storage / HISTORY_FILE, history)
        if proposals or (storage / PROPOSALS_FILE).exists():
            write_json(storage / PROPOSALS_FILE, proposals)
        state._history_on_disk = signature
    except (OSError, TypeError, ValueError):
        logger.warning('could not write transaction history', exc_info=True)


def load_history(storage: str | Path, state) -> None:
    """Read what :func:`save_history` wrote into *state*."""
    storage = Path(storage)
    for name, load, what in (
            (HISTORY_FILE, state.load_history, 'transaction history'),
            (PROPOSALS_FILE, state.load_proposals, 'proposals')):
        path = storage / name
        if not path.is_file():
            continue
        try:
            load(json.loads(path.read_text(encoding='utf-8')))
        except Exception:  # noqa: BLE001 - whatever its shape (DP-7239)
            logger.warning('could not read %s', what, exc_info=True)
