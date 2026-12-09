#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""What the region split of an export leaves in the meshing case.

DP-6678. A case of several regions is exported by running
``splitMeshRegions`` in the meshing case; the region meshes it makes are
then moved to the destination. MEASURED on OpenFOAM 13, 8 Dec 2026, on a
15-core snappy case and a serial Gmsh case of two regions
(``plans/evidence/dp6678/zones/export_leftovers_*.json``; the files named
``_as_it_was`` are the export with this clean-up switched off), the utility
also writes, beside each mesh it read:

* ``constant/cellToRegion``, the region of each cell as a label list;
* ``0/cellToRegion``, the same as a ``volScalarField``;
* ``0/<region>/cellToRegion``, that field cut into each region.

In a parallel case that is ``processorN/constant`` and ``processorN/0`` of
every processor. None of it is moved with the meshes, so every export left
a time directory in the meshing case; and an export that failed between
the split and the move left the region meshes themselves in
``constant/<region>``.

Nothing read them back, in the same measurement. A second export wrote all
of them again and gave the same region meshes, byte for byte: the split
writes ``cellToRegion`` before it reads the field. Running the layer stage
again removed them, because the stage builds the processor directories
again; the export after it gave the same meshes whether the leftovers had
been there or not. But they are not the mesher's, and a time directory that
appears in a meshing case after an export is one more thing to explain. So
what the split made is removed when the export has finished or failed.

The rule is by record, not by name: what was there before the split is
never touched, whatever it is called. In a parallel case
``constant/cellToRegion`` of the case itself is there before the export
(written during the Quality step), and stays.
"""
from __future__ import annotations

import shutil
import time
from pathlib import Path

#: The file ``splitMeshRegions`` writes the region of each cell into.
CELL_TO_REGION = 'cellToRegion'
#: The time directory its fields are written to: the meshing case starts at 0.
SPLIT_TIME = '0'
#: How long a removal the file server still refuses is asked for again. A
#: folder a WSL utility has just used stays held for about 0.15 s.
RELEASE_SECONDS = 1.0
RELEASE_DELAY = 0.05


def mesh_roots(case_root) -> list[Path]:
    """The case and each of its processor directories."""
    case_root = Path(case_root)
    processors = sorted(
        (path for path in case_root.glob('processor[0-9]*')
         if path.is_dir() and path.name[len('processor'):].isdigit()),
        key=lambda path: int(path.name[len('processor'):]))
    return [case_root, *processors]


def split_outputs(root, region_names) -> list[Path]:
    """Every path the split of the mesh in *root* may write, there or not."""
    root = Path(root)
    names = [str(name) for name in region_names if str(name)]
    time_directory = root / SPLIT_TIME
    constant = root / 'constant'
    return [time_directory / CELL_TO_REGION,
            *(time_directory / name for name in names),
            constant / CELL_TO_REGION,
            *(constant / name for name in names)]


def _there(path: Path) -> bool:
    return path.exists() or path.is_symlink()


class SplitLeftovers:
    """What was in the meshing case before the split, and the clean-up.

    Made before anything of the export runs in the meshing case;
    :meth:`remove` afterwards deletes each split output that was not there
    then, and each ``0`` directory that was not there and is empty now.
    """

    def __init__(self, case_root, region_names):
        self.roots = mesh_roots(case_root)
        self.region_names = tuple(str(name) for name in region_names)
        self.before = {
            path for root in self.roots
            for path in (root / SPLIT_TIME,
                         *split_outputs(root, self.region_names))
            if _there(path)}

    def made(self) -> list[Path]:
        """The split outputs that are there now and were not before."""
        return [path for root in self.roots
                for path in split_outputs(root, self.region_names)
                if path not in self.before and _there(path)]

    def _empty_time_directories(self) -> list[Path]:
        found = []
        for root in self.roots:
            directory = root / SPLIT_TIME
            if directory in self.before or directory.is_symlink() \
                    or not directory.is_dir():
                continue
            try:
                if not any(directory.iterdir()):
                    found.append(directory)
            except OSError:
                continue
        return found

    def remove(self, *, sleep=time.sleep, seconds=None) -> list[Path]:
        """Remove what the split made; returns what could not be removed.

        Never raises: this runs when the export has finished or failed, and
        a leftover it cannot remove must not change either outcome.
        """
        limit = RELEASE_SECONDS if seconds is None else float(seconds)
        waited = 0.0
        while True:
            for path in self.made():
                _remove(path)
            for directory in self._empty_time_directories():
                try:
                    directory.rmdir()
                except OSError:
                    pass
            left = [*self.made(), *self._empty_time_directories()]
            if not left or waited + RELEASE_DELAY > limit:
                return left
            sleep(RELEASE_DELAY)
            waited += RELEASE_DELAY


def _remove(path: Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
    except OSError:
        pass
