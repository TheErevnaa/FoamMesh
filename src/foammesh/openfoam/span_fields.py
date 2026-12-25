"""The fields a refinement by span reads, where a parallel run looks for them.

DP-8934. ``surfaceFeatures`` writes the gap at each point of a surface into
the case's ``constant/triSurface``. The surface itself is read from there by
every rank, the field from the rank's own ``processorN/constant/triSurface``
alone, where nothing puts it: "cannot find file
processor0/constant/triSurface/....closeness.internalPointCloseness". Every
rank holds the whole surface, so each is given the whole field.
"""
from __future__ import annotations

import shutil
from pathlib import Path

#: ``internalPointCloseness`` and ``externalPointCloseness``, also gzipped.
_FIELDS = '*.closeness.*PointCloseness*'


def give_to_ranks(case_path) -> int:
    """Copy the fields into every processor case; how many files that made."""
    case = Path(case_path)
    fields = sorted((case / 'constant' / 'triSurface').glob(_FIELDS))
    ranks = sorted(case.glob('processor[0-9]*')) if fields else []
    for rank in ranks:
        folder = rank / 'constant' / 'triSurface'
        folder.mkdir(parents=True, exist_ok=True)
        for old in folder.glob(_FIELDS):    # a field no longer written
            old.unlink()
        for field in fields:
            shutil.copyfile(field, folder / field.name)
    return len(fields) * len(ranks)
